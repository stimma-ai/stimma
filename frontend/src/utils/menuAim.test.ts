import assert from 'node:assert/strict'
import test from 'node:test'
import { createMenuAim, isAimingAt, AIM_REST_MS } from './menuAim.ts'

// A submenu to the right of its parent, rows 200-500 tall.
const submenu = { left: 300, right: 500, top: 200, bottom: 500 }

test('moving diagonally toward a right-hand submenu is aiming', () => {
  // From a trigger row near the top, down and right across sibling rows.
  assert.equal(isAimingAt({ x: 200, y: 210 }, { x: 230, y: 240 }, submenu), true)
})

test('moving straight down the parent menu is not aiming', () => {
  assert.equal(isAimingAt({ x: 200, y: 210 }, { x: 200, y: 250 }, submenu), false)
  assert.equal(isAimingAt({ x: 200, y: 210 }, { x: 190, y: 250 }, submenu), false)
})

test('a steep move that would miss the submenu is not aiming', () => {
  assert.equal(isAimingAt({ x: 200, y: 210 }, { x: 205, y: 500 }, submenu), false)
})

test('a left-hand submenu is aimed at from its right', () => {
  const left = { left: 0, right: 180, top: 100, bottom: 400 }
  assert.equal(isAimingAt({ x: 260, y: 120 }, { x: 230, y: 150 }, left), true)
  assert.equal(isAimingAt({ x: 260, y: 120 }, { x: 290, y: 150 }, left), false)
})

test('a resting pointer stops aiming', () => {
  let t = 0
  const aim = createMenuAim(() => t)
  aim.track(200, 210); t += 10
  aim.track(215, 225); t += 10
  aim.track(230, 240)
  assert.equal(aim.aimingAt(submenu), true)
  t += AIM_REST_MS + 1
  assert.equal(aim.aimingAt(submenu), false)
})
