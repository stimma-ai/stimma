// The item as it is right now: the program's, with every change by hand it does not know of yet.
import test from 'node:test'
import assert from 'node:assert/strict'
import { effective, effectivePart, settingsOf } from './effective.ts'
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

const clip = (over = {}) => ({
  id: 'c', kind: 'clip', track: 'V1', take: 't1', start: 4, duration: 3, src_in: 1, src_out: 4, speed: 1, freeze: 0, hold: false, media_duration: 6, volume_db: -3, mute: false, opacity: 1,
  frame: { mode: 'fill', zoom: 1, x: 0, y: 0 }, transition: { kind: 'cut', duration: 0 }, ov: {}, base: { src_in: 1, src_out: 4, duration: 3, volume_db: -3, mute: false, transition: { kind: 'cut', duration: 0 } }, ...over,
}) as any
const part = (it: any, ov: Override) => effectivePart(it, hand(ov), { fps: 24, duration: 20 }) as any
const times = (it: any) => [it.start, it.duration, it.src_in, it.src_out, it.speed, it.freeze]

test('a shot has the settings the hand gave it, and the program\'s own when it lets go', () => {
  const set: Override = { volume_db: -20, mute: true, adjust: { warmth: 0.5 }, move: { kind: 'in' }, frame: { zoom: 2 }, transition: { kind: 'dissolve', duration: 0.4 } }
  const it = part(clip(), set)
  assert.deepEqual([it.volume_db, it.mute, it.adjust, it.move, it.frame, it.transition], [-20, true, set.adjust, set.move, { mode: 'fill', zoom: 2, x: 0, y: 0 }, set.transition])
  assert.equal(it.ov.volume_db, -20)
  const back = part({ ...it, ov: set }, {})
  assert.deepEqual([back.volume_db, back.mute, back.adjust, back.move, back.frame.zoom, back.transition.kind], [-3, false, null, null, 1, 'cut'])
  const same = clip({ ov: { volume_db: -20 } })
  assert.equal(part(same, { volume_db: -20 }), same)
})

test('a shot is as long as its trims and its speed make it', () => {
  assert.deepEqual(times(part(clip(), { speed: 2 })), [4, 1.5, 1, 4, 2, 0])
  assert.deepEqual(times(part(clip(), { in_delta: 0.5, out_delta: 1, freeze: 0.5 })), [4, 4, 1.5, 5, 1, 0.5])
  assert.deepEqual(times(part(clip({ speed: 2, duration: 1.5, ov: { speed: 2 } }), {})), [4, 3, 1, 4, 1, 0])
  // One that ends at a time of the video stays as long.
  assert.deepEqual(times(part(clip({ until: true }), { speed: 0.5 })), [4, 3, 1, 2.5, 0.5, 0])
  // Trims made on another take say nothing of this one.
  assert.deepEqual(times(part(clip({ ov: { in_delta: 1, trim_take: 't0' } }), { in_delta: 0.5, trim_take: 't1' })), [4, 2.5, 1.5, 4, 1, 0])
})

test('a sound the end of the video cuts off is trimmed from where its recording ends', () => {
  const music = { id: 'm', kind: 'audio', track: 'audio', take: 'm', start: 0, duration: 7, src_in: 0, src_out: 7, envelope: [], ov: {}, base: { src_out: 10 } } as any
  const at = (it: any, ov: Override) => { const n = effectivePart(it, hand(ov), { fps: 24, duration: 7 }) as any; return [n.start, n.duration, n.src_in, n.src_out] }
  assert.deepEqual(at(music, { out_delta: -5 }), [0, 5, 0, 5])
  assert.deepEqual(at(music, { shift: 1 }), [1, 6, 0, 6])
  // And is cut off there again when the trim is taken back.
  assert.deepEqual(at({ ...music, duration: 5, src_out: 5, ov: { out_delta: -5 } }, {}), [0, 7, 0, 7])
})

test('sounds and pictures on top are where they were put', () => {
  const sound = { id: 's', kind: 'audio', track: 'audio', take: 'm', start: 1, duration: 7, src_in: 5, src_out: 12, gain_db: -8, fade_in: 0.5, fade_out: 1, envelope: [], ov: {}, base: { gain_db: -8, fade_in: 0.5, fade_out: 1 } } as any
  const now = part(sound, { in_delta: 0.5, out_delta: -1, shift: 2, fade_in: 0 })
  assert.deepEqual([now.start, now.duration, now.src_in, now.src_out, now.fade_in, now.fade_out], [3.5, 5.5, 5.5, 11, 0, 1])
  const top = part(clip({ track: 'V2', base: { opacity: 0.8 } }), { from_delta: 0.5, to_delta: -0.25, opacity: 0.4 })
  assert.deepEqual([top.start, top.duration, top.opacity], [4.5, 2.25, 0.4])
})
