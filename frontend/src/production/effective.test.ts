// The item as it is right now: the program's, with every change by hand it does not know of yet.
import test from 'node:test'
import assert from 'node:assert/strict'
import { effective, settingsOf } from './effective.ts'
import type { Override } from './types'

const hand = (ov: Override) => (key: keyof Override) => (ov as any)[key]
const who = (over = {}) => ({
  id: 'who', kind: 'graphic', track: 'text', start: 1, duration: 2, size: 1, position: [0.3, 0.8], placed: null, ov: {}, base: { center: [0.31, 0.81] },
  element: { type: 'lower_third', name: 'Jules', role: 'Guide', box: [0.06, 0.74, 0.5, 0.14], panel: '#111114', glow: null }, look: 'plain', look_style: { fill: '#FFFFFF', weight: 700 }, motion: null, ...over,
}) as any
const words = (over = {}) => ({ id: 'w', kind: 'text', track: 'text', text: 'Old', start: 1, duration: 2, size: 1, placed: null, ov: {}, base: { text: 'Old', position: [0.5, 0.2] }, look: 'plain', look_style: { fill: '#FFFFFF' }, motion: null, ...over }) as any

test('an item the program knows all of is itself', () => {
  const it = who({ ov: { element: { name: 'Jules' } } })
  assert.equal(effective(it, hand({ element: { name: 'Jules' } } as any)), it)
})

test('every field changed since is in it', () => {
  const it = effective(who(), hand({ element: { name: 'Nora', panel: false, glow: { size: 0.05 } }, size: 2, position: [0.5, 0.5], fade: 0.4, style: { weight: 300 }, in_delta: 0.5, out_delta: 1 } as any))
  assert.deepEqual([it.element.name, it.element.role, it.element.panel, it.element.glow], ['Nora', 'Guide', null, { size: 0.05 }])
  // Moved and grown as the program will do it, and back to where it was.
  assert.deepEqual(it.element.box, [0, 0.36, 1, 0.28])
  assert.deepEqual(settingsOf(it as any).box, [0.06, 0.74, 0.5, 0.14])
  assert.deepEqual([it.start, it.duration, it.size, it.placed], [1.5, 2.5, 2, [0.5, 0.5]])
  assert.deepEqual([it.look_style, it.ov!.fade], [{ fill: '#FFFFFF', weight: 300 }, 0.4])
})

test('words back to the program\'s own are those, whatever the video still shows', () => {
  const it = words({ text: 'New', placed: [0.1, 0.1], size: 2, ov: { text: 'New', position: [0.1, 0.1], size: 2 } })
  const now = effective(it, hand({ text: null } as any))
  assert.deepEqual([now.text, (now as any).placed, now.size], ['Old', [0.5, 0.2], 1])
})

test('another look starts over from it', () => {
  const now = effective(words(), hand({ look: 'neon', style: { weight: 400 } } as any))
  assert.deepEqual([now.look, now.restyled, now.ov!.style], ['neon', true, { weight: 400 }])
})

test('keys of another way in are on their way until the program has written them', () => {
  const keys = { scale: [[0, 0.6, 'linear', 'enter'], [0.5, 1, 'overshoot', 'enter']] }
  const it = words({ motion: { keys, enter: { kind: 'pop', dur: 0.5 } } })
  const picked = effective(it, hand({ motion: { enter: { kind: 'words' } } } as any))
  assert.deepEqual(picked.pending, ['opacity', 'scale', 'reveal'])
  assert.equal(picked.motion!.enter!.dur, 0.9)
  // A list of the hand's is known at once.
  assert.ok(!effective(it, hand({ motion: { keys: { scale: [[0, 1, 'linear']] } } } as any)).pending)
  // One undone is not: what is under it only the program knows.
  assert.deepEqual(effective({ ...it, ov: { motion: { keys: { scale: [[0, 1, 'linear']] } } } } as any, hand({})).pending, ['scale'])
})
