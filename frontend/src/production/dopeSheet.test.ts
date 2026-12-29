// The dope sheet's arithmetic: keys moved, snapped, picked in a box, taken out,
// eased and added, and what that writes into the draft (one undo step).
import test from 'node:test'
import assert from 'node:assert/strict'
import * as sheet from './dopeSheet.ts'
import { applyLists, keySig, keysInBox, keysOf, listsForPreset, moments, moveRange, parseRef, presetKeys, reach, refName, remapPicks, snapDt, stackOf, storable, valueNow, type Animated } from './dopeSheet.ts'
import { valueAt, type Key } from './motion.ts'
import { emptyEdits } from './edits.ts'
import { emptyHistory, record, undoStep } from './history.ts'

// Most of these are about times and values: keys without where they came from.
const bare = (v: any): any => (Array.isArray(v) ? (v.length === 4 && ['enter', 'exit', 'hand'].includes(v[3]) ? v.slice(0, 3) : v.map(bare)) : v && typeof v === 'object' ? Object.fromEntries(Object.entries(v).map(([k, x]) => [k, bare(x)])) : v)
const movedKeys = (...a: Parameters<typeof sheet.movedKeys>) => bare(sheet.movedKeys(...a)) as sheet.KeyChange
const removedKeys = (...a: Parameters<typeof sheet.removedKeys>) => bare(sheet.removedKeys(...a)) as sheet.KeyChange
const easedKeys = (...a: Parameters<typeof sheet.easedKeys>) => bare(sheet.easedKeys(...a)) as sheet.KeyChange
const addedKey = (...a: Parameters<typeof sheet.addedKey>) => bare(sheet.addedKey(...a)) as sheet.KeyChange
const changedKey = (...a: Parameters<typeof sheet.changedKey>) => bare(sheet.changedKey(...a)) as sheet.KeyChange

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
  const lists = movedKeys([it], [ref('opacity', 1)], 0.25, 24).lists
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
  const lists = movedKeys([it], [ref('opacity', 2), ref('opacity', 3)], -1, 24).lists
  assert.deepEqual(lists.title.opacity.slice(2), [[-1.5, 1, 'linear'], [-1.0001, 0, 'in']])
  // Later than the end: the group stops where its last key reaches the end.
  assert.deepEqual(moveRange([it], [ref('opacity', 2), ref('opacity', 3)]).map(v => Math.round(v * 1e4) / 1e4), [-3.5, 0.0001])
  const late = movedKeys([it], [ref('opacity', 2), ref('opacity', 3)], 2, 24).lists
  assert.deepEqual(late.title.opacity.slice(2), [[-0.4999, 1, 'linear'], [-0.0001, 0, 'in']])
  // Earlier than the start: it stops at the start, the keys keep their spacing.
  // Landing on the keys at the start, they take their places.
  const early = movedKeys([it], [ref('opacity', 1), ref('scale', 1)], -2, 24).lists
  assert.deepEqual([early.title.opacity[0], early.title.scale], [[0, 1, 'out'], [[0, 1, 'overshoot']]])
})

test('keys of several items move together', () => {
  const a = title()
  const b = { ...title(), id: 'name', start: 7, duration: 2 }
  const lists = movedKeys([a, b], [ref('scale', 1), ref('scale', 1, 'name')], 0.5, 24).lists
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
  // A key at 0.25 s at the value there now, in its place in time; the curve passes through it.
  const added = addedKey(it, 'scale', 0.25, 24)
  assert.deepEqual(added.lists.title.scale.map(k => k[0]), [0, 0.25, 0.5])
  assert.equal(added.picks[0].ref.i, 1)
  assert.ok(Math.abs(Number(added.lists.title.scale[1][1]) - Number(valueNow(it, 'scale', 0.25))) < 1e-4)
  // Where there is one already, or within half a frame of it, that one is picked and none is added.
  for (const t of [0.5, 0.485, 0.52]) assert.deepEqual(addedKey(it, 'scale', t, 24), { lists: {}, picks: [{ ref: ref('scale', 1), key: [0.5, 1, 'overshoot'] }] })
  assert.equal(addedKey(it, 'scale', 0.45, 24).lists.title.scale.length, 3)
  // At the very end, the key counted from the end is the one there.
  assert.deepEqual(addedKey(it, 'opacity', 4, 24).picks[0].ref, ref('opacity', 3))
  // A property with no keys starts from how it is drawn.
  assert.deepEqual(addedKey(it, 'rotation', 1, 24).lists.title.rotation, [[1, 0, 'smooth']])
  assert.equal(valueNow({ ...it, look_style: { fill: '#000000' }, motion: { keys: { color: [[0, '#000000', 'linear'], [1, '#FFFFFF', 'linear']] } } }, 'color', 0.5), '#808080')
})

test('a change writes the hand motion over what was set, keeps the ways in and out, and is one undo step', () => {
  const it = { ...title(), ov: { motion: { enter: { kind: 'fade' }, keys: { rotation: [[0, 5, 'smooth']] } } } } as Animated
  const before = emptyEdits()
  const hand = () => it.ov!.motion
  const after = applyLists(before, hand, movedKeys([it], [ref('opacity', 1), ref('scale', 1)], 0.25, 24).lists)
  const motion = after.overrides.title.motion as any
  assert.deepEqual(motion.enter, { kind: 'fade' })
  assert.deepEqual(motion.keys.rotation, [[0, 5, 'smooth']])
  assert.deepEqual([motion.keys.opacity[1][0], motion.keys.scale[1][0]], [0.75, 0.75])
  const h = record(emptyHistory(), before, after)
  assert.equal(h.undo.length, 1)
  const back = undoStep(h, after)!
  assert.deepEqual(back.draft, before)
  // A second change builds on the draft, not on what came saved.
  const again = applyLists(after, id => after.overrides[id].motion, easedKeys([it], [ref('rotation', 0)], 'linear').lists)
  assert.deepEqual((again.overrides.title.motion as any).keys.opacity[1][0], 0.75)
})

test('a key moved onto another of its property takes its place, and its value is the one that holds', () => {
  const it = title()
  // The fade-out's first key (3.5 s) dragged onto the fade-in's end (0.5 s).
  const { lists, picks } = movedKeys([it], [ref('opacity', 2)], -3, 24)
  assert.deepEqual(lists.title.opacity, [[0, 0, 'linear'], [-3.5, 1, 'linear'], [-0.0001, 0, 'in']])
  // The moved key is picked where it went.
  assert.deepEqual(picks, [{ ref: ref('opacity', 1), key: [-3.5, 1, 'linear'] }])
  // Another property's key at that moment stays.
  assert.equal(movedKeys([it], [ref('opacity', 2)], -3, 24).lists.title.scale, undefined)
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
  const key = addedKey(it, 'opacity', 0.8, 24).lists.title.opacity[1]
  assert.deepEqual(key, [0.8, 1, 'smooth'])
  assert.equal(storable('rotation', -5000), -3600)
  assert.equal(storable('color', '#abc'), '#AABBCC')
  assert.equal(storable('color', '#a1b2c3'), '#A1B2C3')
})

// Words 1 s long with turns 2 and 3 s in: what a trim leaves behind.
const trimmed = () => ({ ...title(), duration: 1, motion: { keys: { rotation: [[0, -8, 'linear'], [2, 0, 'overshoot'], [3, 5, 'out']] } } } as Animated)

test('keys past a trimmed end are drawn at the end, and come back in as far apart as they were', () => {
  const it = trimmed()
  const ks = keysOf(it, 'rotation')
  assert.deepEqual(ks.map(k => [k.at, k.real, k.past]), [[2, 2, false], [3, 4, true], [3, 5, true]])
  const both = [ref('rotation', 1), ref('rotation', 2)]
  // Taken hold of at the end and dragged 0.1 s earlier: the first lands there, the other stays 1 s behind it.
  const d = reach(ks[1], -0.1)
  assert.deepEqual(movedKeys([it], both, d, 24).lists.title.rotation, [[0, -8, 'linear'], [0.9, 0, 'overshoot'], [1.9, 5, 'out']])
  // The second alone comes in from its own place.
  assert.deepEqual(movedKeys([it], [both[1]], reach(ks[2], -0.4), 24).lists.title.rotation[2], [0.6, 5, 'out'])
  // Further out there is nowhere to go, and one in its item just goes along with the pointer.
  assert.equal(reach(ks[1], 0.3), 0)
  assert.equal(reach(ks[0], 0.3), 0.3)
})

test('keys become one only when they land at one moment: half a frame', () => {
  const it = { ...title(), motion: { keys: { scale: [[0, 0, 'linear'], [1, 1, 'out'], [2, 2, 'in']] } } } as Animated
  const at = (dt: number) => movedKeys([it], [ref('scale', 1)], dt, 24).lists.title.scale.map(k => k[1])
  assert.deepEqual(at(1.02), [0, 1])
  assert.deepEqual(at(0.98), [0, 1])
  assert.deepEqual(at(0.95), [0, 1, 2])
  // A key counted from the end (0.0001 s before it) and one at the end are at one moment.
  const end = { ...title(), motion: { keys: { opacity: [[3, 1, 'out'], [-0.0001, 0, 'in']] } } } as Animated
  assert.deepEqual(movedKeys([end], [ref('opacity', 0)], 1, 24).lists.title.opacity, [[4, 1, 'out']])
  // Two at one moment already, moved together, come out as one.
  const two = { ...title(), motion: { keys: { scale: [[1, 1, 'out'], [1, 2, 'in']] } } } as Animated
  assert.deepEqual(movedKeys([two], [ref('scale', 0), ref('scale', 1)], 0.5, 24).lists.title.scale, [[1.5, 2, 'in']])
})

test('the keys drawn in one place, in time order, with where each really is', () => {
  const it = { ...title(), duration: 1, motion: { keys: { rotation: [[3, 5, 'out'], [0, -8, 'linear'], [2, 0, 'overshoot']] } } } as Animated
  assert.deepEqual(stackOf(keysOf(it, 'rotation'), refName(ref('rotation', 0))).map(k => [k.i, k.at, k.real]), [[2, 3, 4], [0, 3, 5]])
  assert.deepEqual(stackOf(keysOf(it, 'rotation'), refName(ref('rotation', 1))).map(k => k.i), [1])
})

test('a color sampled on an overshoot stays a color', () => {
  const it = { ...title(), motion: { keys: { color: [[0, '#FFFFFF', 'linear'], [1, '#000000', 'overshoot']] } } } as Animated
  assert.equal(addedKey(it, 'color', 0.8, 24).lists.title.color[1][1], '#000000')
  const up = { ...title(), motion: { keys: { color: [[0, '#000000', 'linear'], [1, '#FFFFFF', 'overshoot']] } } } as Animated
  assert.equal(valueNow(up, 'color', 0.8), '#FFFFFF')
})

test('one key changed leaves the rest of its list, and holds what the program takes', () => {
  const it = title()
  const { lists, picks } = changedKey(it, 'opacity', 1, { v: 1.4 })
  assert.deepEqual(lists, { title: { opacity: [[0, 0, 'linear'], [0.5, 1, 'out'], [-0.5, 1, 'linear'], [-0.0001, 0, 'in']] } })
  assert.deepEqual(picks, [{ ref: ref('opacity', 1), key: [0.5, 1, 'out'] }])
  assert.deepEqual(changedKey(it, 'opacity', 9, { v: 1 }), { lists: {}, picks: [] })
})

test('ways in and out write the keys the program writes', () => {
  // From backend/productions/motion.py preset(..., base_tracking=20).
  const want: Array<[string, any, Record<string, unknown>]> = [
    ['enter', {'kind': 'fade'}, {'opacity': [[0.0, 0.0, 'linear', 'enter'], [0.5, 1.0, 'out', 'enter']]}],
    ['enter', {'kind': 'slide'}, {'opacity': [[0.0, 0.0, 'linear', 'enter'], [0.5, 1.0, 'out', 'enter']], 'y': [[0.0, 0.06, 'linear', 'enter'], [0.5, 0.0, 'out', 'enter']]}],
    ['enter', {'kind': 'slide', 'from': 'left', 'dur': 0.7}, {'opacity': [[0.0, 0.0, 'linear', 'enter'], [0.7, 1.0, 'out', 'enter']], 'x': [[0.0, -0.06, 'linear', 'enter'], [0.7, 0.0, 'out', 'enter']]}],
    ['enter', {'kind': 'slide', 'from': 'up', 'dur': 0.7}, {'opacity': [[0.0, 0.0, 'linear', 'enter'], [0.7, 1.0, 'out', 'enter']], 'y': [[0.0, -0.06, 'linear', 'enter'], [0.7, 0.0, 'out', 'enter']]}],
    ['enter', {'kind': 'pop'}, {'opacity': [[0.0, 0.0, 'linear', 'enter'], [0.5, 1.0, 'out', 'enter']], 'scale': [[0.0, 0.6, 'linear', 'enter'], [0.5, 1.0, 'overshoot', 'enter']]}],
    ['enter', {'kind': 'blur'}, {'opacity': [[0.0, 0.0, 'linear', 'enter'], [0.5, 1.0, 'out', 'enter']], 'blur': [[0.0, 0.35, 'linear', 'enter'], [0.5, 0.0, 'out', 'enter']]}],
    ['enter', {'kind': 'spread'}, {'opacity': [[0.0, 0.0, 'linear', 'enter'], [0.5, 1.0, 'out', 'enter']], 'tracking': [[0.0, 420.0, 'linear', 'enter'], [0.5, 20.0, 'out', 'enter']]}],
    ['enter', {'kind': 'wipe'}, {'reveal': [[0.0, 0.0, 'linear', 'enter'], [0.5, 1.0, 'out', 'enter']]}],
    ['enter', {'kind': 'typewriter'}, {'reveal': [[0.0, 0.0, 'linear', 'enter'], [1.0, 1.0, 'linear', 'enter']]}],
    ['enter', {'kind': 'words'}, {'reveal': [[0.0, 0.0, 'linear', 'enter'], [0.9, 1.0, 'out', 'enter']]}],
    ['enter', {'kind': 'letters'}, {'reveal': [[0.0, 0.0, 'linear', 'enter'], [0.8, 1.0, 'out', 'enter']]}],
    ['enter', {'kind': 'draw'}, {'draw': [[0.0, 0.0, 'linear', 'enter'], [1.2, 1.0, 'smooth', 'enter']]}],
    ['exit', {'kind': 'fade'}, {'opacity': [[-0.5, 1.0, 'linear', 'exit'], [-0.0001, 0.0, 'in', 'exit']]}],
    ['exit', {'kind': 'slide'}, {'opacity': [[-0.5, 1.0, 'linear', 'exit'], [-0.0001, 0.0, 'in', 'exit']], 'y': [[-0.5, 0.0, 'linear', 'exit'], [-0.0001, -0.06, 'in', 'exit']]}],
    ['exit', {'kind': 'slide', 'from': 'left', 'dur': 0.7}, {'opacity': [[-0.7, 1.0, 'linear', 'exit'], [-0.0001, 0.0, 'in', 'exit']], 'x': [[-0.7, 0.0, 'linear', 'exit'], [-0.0001, 0.06, 'in', 'exit']]}],
    ['exit', {'kind': 'slide', 'from': 'up', 'dur': 0.7}, {'opacity': [[-0.7, 1.0, 'linear', 'exit'], [-0.0001, 0.0, 'in', 'exit']], 'y': [[-0.7, 0.0, 'linear', 'exit'], [-0.0001, 0.06, 'in', 'exit']]}],
    ['exit', {'kind': 'pop'}, {'opacity': [[-0.5, 1.0, 'linear', 'exit'], [-0.0001, 0.0, 'out', 'exit']], 'scale': [[-0.5, 1.0, 'linear', 'exit'], [-0.0001, 0.6, 'anticipate', 'exit']]}],
    ['exit', {'kind': 'blur'}, {'opacity': [[-0.5, 1.0, 'linear', 'exit'], [-0.0001, 0.0, 'out', 'exit']], 'blur': [[-0.5, 0.0, 'linear', 'exit'], [-0.0001, 0.35, 'in', 'exit']]}],
    ['exit', {'kind': 'spread'}, {'opacity': [[-0.5, 1.0, 'linear', 'exit'], [-0.0001, 0.0, 'out', 'exit']], 'tracking': [[-0.5, 20.0, 'linear', 'exit'], [-0.0001, 420.0, 'in', 'exit']]}],
    ['exit', {'kind': 'wipe'}, {'reveal': [[-0.5, 1.0, 'linear', 'exit'], [-0.0001, 0.0, 'in', 'exit']]}],
    ['exit', {'kind': 'fade', 'dur': 0.4, 'delay': 0.2, 'ease': 'smooth'}, {'opacity': [[-0.6, 1.0, 'linear', 'exit'], [-0.2, 0.0, 'smooth', 'exit']]}],
  ]
  for (const [side, spec, keys] of want) assert.deepEqual(presetKeys(side as 'enter' | 'exit', spec, 20), keys, `${side} ${JSON.stringify(spec)}`)
})

test('in a list from before keys were marked, a way in or out chosen takes its place at its end', () => {
  const it = title()
  const pop = { kind: 'pop', dur: 0.5 }
  const fade = { kind: 'fade', dur: 0.5 }
  // The way in's last key moved to 1.2 s, and a key of the hand's own at 2 s.
  const hand = { opacity: [[0, 0, 'linear'], [1.2, 1, 'out'], [2, 0.5, 'smooth'], [-0.5, 1, 'linear'], [-0.0001, 0, 'in']] as Key[] }
  const kept = [[2, 0.5, 'smooth'], [-0.5, 1, 'linear'], [-0.0001, 0, 'in']]
  // None: its keys go, the rest stays. A list nobody wrote follows by itself.
  assert.deepEqual(bare(listsForPreset(it, hand, 'enter', pop, null, 24)), { opacity: kept })
  // Another: its keys are there instead.
  assert.deepEqual(bare(listsForPreset(it, hand, 'enter', pop, fade, 24)), { opacity: [[0, 0, 'linear'], [0.5, 1, 'out'], ...kept] })
  // The same, longer.
  assert.deepEqual(bare(listsForPreset(it, hand, 'enter', pop, { kind: 'pop', dur: 1 }, 24).opacity.slice(0, 2)), [[0, 0, 'linear'], [1, 1, 'out']])
  // At the other end: moved earlier and its value changed, it is still the way out's.
  const out = { opacity: [[0, 0, 'linear'], [0.5, 1, 'out'], [-1.5, 0.9, 'linear'], [-0.0001, 0, 'in']] as Key[] }
  assert.deepEqual(bare(listsForPreset(it, out, 'exit', fade, null, 24)), { opacity: [[0, 0, 'linear'], [0.5, 1, 'out']] })
  // Nothing left: an empty list, so that nothing of the way in shows.
  assert.deepEqual(bare(listsForPreset(it, { scale: [[0.3, 0.6, 'linear'], [0.9, 1, 'overshoot']] }, 'enter', pop, null, 24)), { scale: [] })
  // What the program itself wrote at that end makes room too, and with the hand's own keys stays the rest of the time.
  const program = { ...it, motion: { ...it.motion!, own: { opacity: [[0, 1, 'linear'], [0.4, 0.2, 'smooth'], [3, 1, 'smooth']] } } } as any
  assert.deepEqual(bare(listsForPreset(program, {}, 'enter', null, fade, 24)), { opacity: [[0, 0, 'linear'], [0.5, 1, 'out'], [3, 1, 'smooth']] })
  // A way in's own key taken out by hand: a key of the hand's far behind is not mistaken for it.
  assert.deepEqual(bare(listsForPreset(it, { opacity: [[0, 0, 'linear'], [2, 0.5, 'smooth']] }, 'enter', pop, null, 24)), { opacity: [[2, 0.5, 'smooth']] })
})

test('a copy moves the same way: its ways in and out, and the lists of the program and the hand', () => {
  const it = { ...title(), motion: { ...title().motion!, enter: { kind: 'pop', dur: 0.5 }, exit: { kind: 'fade', dur: 0.5 }, own: { rotation: [[0, -8, 'smooth']] }, keys: { ...title().motion!.keys, rotation: [[0, -8, 'smooth']] } },
    ov: { motion: { keys: { scale: [[0, 0.6, 'linear'], [0.5, 1, 'overshoot']], blur: [] } } } } as unknown as Animated
  assert.deepEqual(bare(sheet.motionForCopy(it)), { enter: { kind: 'pop', dur: 0.5 }, exit: { kind: 'fade', dur: 0.5 },
    keys: { rotation: [[0, -8, 'smooth']], scale: [[0, 0.6, 'linear'], [0.5, 1, 'overshoot']], blur: [] } })
  assert.equal(sheet.motionForCopy({ ...it, motion: null }), null)
  // Words that came in as a voice said them keep their moments.
  assert.deepEqual((sheet.motionForCopy({ ...it, motion: { ...it.motion!, times: [0, 0.4] } }) as any).times, [0, 0.4])
})

test('a way in or out replaces exactly the keys the one before it wrote', () => {
  // A pop with its keys marked, as the program sends them, changed by hand every way there is.
  const it = title()
  const pop = { kind: 'pop', dur: 0.5 }
  it.motion!.keys = { scale: presetKeys('enter', pop).scale, opacity: [...presetKeys('enter', pop).opacity, ...presetKeys('exit', { kind: 'fade' }).opacity] }
  const live = (keys: Record<string, Key[]>) => ({ ...it, motion: { ...it.motion!, keys: { ...it.motion!.keys, ...keys } } })
  // Moved, valued and eased anew, both of them, with one of the hand's own in between and one behind.
  let scale = sheet.movedKeys([it], [ref('scale', 0), ref('scale', 1)], 0.3, 24).lists.title.scale
  for (const [i, v, e] of [[0, 0.2, 'smooth'], [1, 1.4, 'smooth']] as const) scale = sheet.changedKey(live({ scale }), 'scale', i, { v, e }).lists.title.scale
  scale = sheet.easedKeys([live({ scale })], [ref('scale', 1)], 'in').lists.title.scale
  scale = sheet.addedKey(live({ scale }), 'scale', 0.55, 24).lists.title.scale
  scale = sheet.addedKey(live({ scale }), 'scale', 3, 24).lists.title.scale
  assert.deepEqual(scale.map(k => [k[0], k[3]]), [[0.3, 'enter'], [0.55, 'hand'], [0.8, 'enter'], [3, 'hand']])
  const mine = scale.filter(k => k[3] === 'hand')
  assert.deepEqual(listsForPreset(it, { scale }, 'enter', pop, null, 24), { scale: mine })
  assert.deepEqual(listsForPreset(it, { scale }, 'enter', pop, { kind: 'pop', dur: 1 }, 24).scale.map(k => [k[0], k[3]]), [[0, 'enter'], [0.55, 'hand'], [1, 'enter'], [3, 'hand']])
  // Its keys all taken out by hand: there is nothing to replace, and what is there is the hand's.
  assert.deepEqual(listsForPreset(it, { scale: mine }, 'enter', pop, null, 24), { scale: mine })
  // Written to the draft, they keep their marks.
  const e = applyLists(emptyEdits(), () => null, { title: { scale } })
  assert.deepEqual((e.overrides.title.motion as any).keys.scale, scale)
})

test('the person\'s own key stays where a way in comes past it, and the way in gives way', () => {
  const it = title()
  const fade = (dur: number) => ({ kind: 'fade', dur })
  it.motion = { keys: { opacity: [...presetKeys('enter', fade(0.5)).opacity, ...presetKeys('exit', fade(0.5)).opacity] }, enter: fade(0.5), exit: fade(0.5) }
  const began = sheet.addedKey(it, 'opacity', 1, 24).lists.title.opacity
  let list = began
  let before = fade(0.5)
  const seen: number[] = []
  // The length dragged out past the key and back, a step at a time, each over the one before.
  for (let dur = 0.55; dur < 1.51; dur += 0.05) { const next = fade(Math.round(dur * 100) / 100); list = listsForPreset(it, { opacity: list }, 'enter', before, next, 24).opacity; before = next; seen.push(list.filter(k => k[3] === 'enter').length); assert.ok(list.some(k => k[0] === 1 && k[3] === 'hand')) }
  // Right at it there is one key, the person's.
  assert.ok(seen.includes(1) && seen.at(-1) === 2)
  for (let dur = 1.45; dur > 0.49; dur -= 0.05) { const next = fade(Math.round(dur * 100) / 100); list = listsForPreset(it, { opacity: list }, 'enter', before, next, 24).opacity; before = next }
  assert.deepEqual(list, began)
  // The way out's keys are nobody's to take, however far the way in comes.
  assert.equal(listsForPreset(it, { opacity: began }, 'enter', fade(0.5), fade(3.5), 24).opacity.filter(k => k[3] === 'exit').length, 2)
})

test('a list from before there were marks is marked at both ends the first time it is changed', () => {
  const it = title()
  it.motion!.exit = { kind: 'fade', dur: 0.5 }
  const old: Key[] = [[0, 0, 'linear'], [0.9, 1, 'out'], [2, 0.5, 'smooth'], [-0.7, 1, 'linear'], [-0.0001, 0, 'in']]
  const marks = (l: Key[]) => l.map(k => k[3])
  const want = ['enter', 'enter', 'hand', 'exit', 'exit']
  // By another way in, and then the way out turned off: nothing of either is left behind.
  const slid = listsForPreset(it, { opacity: old }, 'enter', { kind: 'pop', dur: 0.5 }, { kind: 'slide', dur: 0.5 }, 24)
  assert.deepEqual(marks(slid.opacity), want)
  assert.deepEqual(listsForPreset(it, slid, 'exit', { kind: 'fade', dur: 0.5 }, null, 24).opacity.map(k => k[3]), ['enter', 'enter', 'hand'])
  // Or by a key of it.
  const live = { ...it, motion: { ...it.motion!, keys: { opacity: old } } } as Animated
  assert.deepEqual(marks(sheet.movedKeys([live], [ref('opacity', 1)], 0.1, 24).lists.title.opacity), want)
  assert.deepEqual(marks(sheet.changedKey(live, 'opacity', 2, { v: 0.4 }).lists.title.opacity), want)
  // What the program wrote itself says nothing, until the hand changes it.
  const own = { ...live, motion: { keys: { rotation: [[0, 5, 'smooth'], [1, 0, 'smooth']] }, own: { rotation: [[0, 5, 'smooth'], [1, 0, 'smooth']] } } } as any
  assert.deepEqual(marks(sheet.changedKey(own, 'rotation', 1, { v: 2 }).lists.title.rotation), [undefined, 'hand'])
})

test('two moved keys less than half a frame apart land as one', () => {
  const it = { ...title(), motion: { keys: { scale: [[1, 1, 'out'], [1.015, 2, 'in'], [1.1, 3, 'in']] } } } as Animated
  assert.deepEqual(movedKeys([it], [ref('scale', 0), ref('scale', 1), ref('scale', 2)], 0.5, 24).lists.title.scale, [[1.515, 2, 'in'], [1.6, 3, 'in']])
})
