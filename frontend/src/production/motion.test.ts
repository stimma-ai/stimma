// The player moves drawn elements with the same numbers as the exporter
// (backend/productions/motion.py); these are that module's values.
import test from 'node:test'
import assert from 'node:assert/strict'
import { ease, movedAt, valueAt, type Key } from './motion.ts'

const near = (a: number, b: number) => assert.ok(Math.abs(a - b) < 1e-5, `${a} != ${b}`)

test('eases match the exporter', () => {
  const want: Record<string, number> = { linear: 0.3, smooth: 0.108, in: 0.027, out: 0.657, snappy: 0.83193, overshoot: 0.907132, anticipate: -0.0802 }
  for (const [name, v] of Object.entries(want)) near(ease(name, 0.3), v)
})

test('keyframes from the start and from the end match the exporter', () => {
  const keys: Key[] = [[0, 0.6, 'linear'], [0.5, 1.0, 'overshoot'], [-0.4, 1.0, 'linear'], [-0.0001, 0.0, 'in']]
  const want: Array<[number, number]> = [[0, 0.6], [0.1, 0.882321], [0.25, 1.035079], [0.4, 1.01858], [0.5, 1], [1, 1], [2.6, 1], [2.8, 0.874906], [2.9999, 0]]
  for (const [t, v] of want) near(valueAt(keys, t, 3, 1), v)
  assert.equal(valueAt(undefined, 1, 3, 7), 7)
})

test('moves are in output pixels', () => {
  const m = movedAt({ keys: { x: [[0, 0.1, 'linear']], rotation: [[0, 12, 'linear']] } }, 0.5, 2, 1280, 720)
  assert.deepEqual(m, { dx: 128, dy: 0, rotation: 12, scale: 1, opacity: 1 })
})
