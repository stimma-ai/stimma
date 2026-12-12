import { test } from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import {
  nearestAllowed, planCrop, planEdit, planFinalSize, planJob, fitEnvelope, envelopeFromSchema,
  type Pair, type EditPlan,
} from './sizing.ts'

// One copy of the vectors, shared with backend/tests/test_sizing.py.
const vectors = JSON.parse(readFileSync(new URL('../../tests/fixtures/sizingVectors.json', import.meta.url), 'utf8'))

test('reproduces every shared sizing vector', () => {
  assert.ok(vectors.cases.length > 0)
  for (const c of vectors.cases) {
    const list = vectors.lists[c.list] as Pair[]
    const [w, h] = c.input
    const label = `${c.list} ${w}x${h}`
    assert.deepEqual(nearestAllowed(list, w, h), c.nearestAllowed, `${label} nearestAllowed`)
    assert.deepEqual(planCrop(list, w, h), c.planCrop, `${label} planCrop`)
    assert.deepEqual(planEdit(list, w, h), c.planEdit, `${label} planEdit`)
    assert.deepEqual(planEdit(list, w, h, 4194304), c.planEdit4MP, `${label} planEdit4MP`)
  }
})

test('a listed 2K or 4K pair is kept, never collapsed to 1K', () => {
  const nb3 = vectors.lists['nano-banana-3'] as Pair[]
  assert.deepEqual(nearestAllowed(nb3, 2048, 2048), [2048, 2048])
  assert.deepEqual(nearestAllowed(nb3, 2720, 1530), [2720, 1530])
  assert.deepEqual(nearestAllowed(nb3, 3840, 2160), [2720, 1530])
})

const env = envelopeFromSchema({
  width: { minimum: 256, maximum: 4096, 'x-step': 16, 'x-min-pixels': 655360, 'x-max-pixels': 8294400, 'x-min-aspect': 1 / 3, 'x-max-aspect': 3 },
  height: { minimum: 256, maximum: 4096 },
})!

test('envelope fit keeps shape, scales into pixel bounds and rounds to the step', () => {
  assert.deepEqual(fitEnvelope(env, 1024, 1024), { width: 1024, height: 1024, aspectClamped: false })
  const big = fitEnvelope(env, 8000, 4500)
  assert.equal(big.aspectClamped, false)
  assert.ok(big.width * big.height <= 8294400)
  assert.equal(big.width % 16, 0)
  assert.ok(Math.abs(big.width / big.height - 16 / 9) < 0.01)
  const small = fitEnvelope(env, 512, 512)
  assert.ok(small.width * small.height >= 655360)
})

test('envelope fit clamps an extreme shape and the plan crops back to it', () => {
  const fit = fitEnvelope(env, 3000, 600)
  assert.equal(fit.aspectClamped, true)
  assert.ok(fit.width / fit.height <= 3 + 1e-9)
  const plan = planJob([3000, 600], null, null, env)!
  const [fw, fh] = planFinalSize(plan)
  assert.ok(Math.abs(fw / fh - 5) < 0.01)
})

test('envelope frame job resizes the input with no output crop', () => {
  const plan = planJob([1600, 1200], [3200, 2400], null, env)!
  assert.equal('mode' in plan && plan.mode, 'trim')
  assert.deepEqual(plan.request, [1600, 1200])
  assert.deepEqual(planFinalSize(plan), [1600, 1200])
})

test('envelopeFromSchema ignores list and freeform tools', () => {
  assert.equal(envelopeFromSchema({ width: { 'x-allowed-dimensions': [[1024, 1024]] } }), null)
  assert.equal(envelopeFromSchema({ width: { minimum: 256 } }), null)
})

import { cropLevels, editLevels, levelByTier, planFinalSize as finalOf } from './sizing.ts'

test('every offered crop level plans back to the size it shows', () => {
  for (const [name, list] of Object.entries(vectors.lists) as [string, Pair[]][]) {
    for (const [a, b] of [[1, 1], [4, 3], [3, 2], [16, 9], [21, 9], [9, 16], [5, 4], [2, 3]]) {
      for (const level of cropLevels(list, a, b)) {
        const plan = planCrop(list, level.target[0], level.target[1])
        assert.deepEqual(finalOf(plan), level.final, `${name} ${a}:${b} ${level.target}`)
        assert.ok(Math.abs(level.final[0] / level.final[1] - a / b) < 0.01 * (a / b) + 2 / level.final[1])
      }
    }
  }
})

test('every offered edit level plans back to its native size', () => {
  for (const [name, list] of Object.entries(vectors.lists) as [string, Pair[]][]) {
    for (const [w, h] of [[1000, 1500], [1920, 1080], [3000, 1000], [777, 777], [600, 2400]]) {
      for (const level of editLevels(list, w, h)) {
        const plan = planEdit(list, w, h, level.target[0] * level.target[1])
        assert.deepEqual(plan.request, level.request, `${name} ${w}x${h} ${level.target}`)
      }
    }
  }
})

// A Seedream-like envelope: 1:16 to 16:1, 0.88 to 16 MP.
const seedream = (step: number) => envelopeFromSchema({
  width: { minimum: 256, maximum: 8192, 'x-step': step, 'x-min-pixels': 921600, 'x-max-pixels': 16777216, 'x-min-aspect': 1 / 16, 'x-max-aspect': 16 },
  height: { minimum: 256, maximum: 8192 },
})!

function inside(e: ReturnType<typeof seedream>, w: number, h: number): boolean {
  return w % e.step === 0 && h % e.step === 0 && w >= e.minWidth && w <= e.maxWidth && h >= e.minHeight && h <= e.maxHeight
    && w * h >= e.minPixels && w * h <= e.maxPixels && w / h >= e.minAspect - 1e-12 && w / h <= e.maxAspect + 1e-12
}

test('envelope fit never leaves an aspect bound after rounding (256×4160 on a 1:16 model)', () => {
  for (const step of [16, 1]) {
    const e = seedream(step)
    const fit = fitEnvelope(e, 256, 4160)
    assert.ok(inside(e, fit.width, fit.height), `step ${step}: ${fit.width}x${fit.height}`)
    assert.ok(fit.height / fit.width <= 16 + 1e-12)
  }
  assert.deepEqual(fitEnvelope(seedream(16), 256, 4160), { width: 256, height: 4096, aspectClamped: true })
})

test('envelope fit lands inside every bound across many sizes, at step 16 and step 1', () => {
  // A 32-bit integer LCG: exact, so inputs are spread off the step grid.
  let s = 11
  const r = () => { s = (Math.imul(s, 1103515245) + 12345) >>> 0; return s >>> 8 }
  let offGrid = 0
  for (const step of [16, 1]) {
    const e = seedream(step)
    for (let i = 0; i < 400; i++) {
      const w = 32 + r() % 12000, h = 32 + r() % 12000
      if (step === 16 && (w % 16 || h % 16)) offGrid++
      const fit = fitEnvelope(e, w, h)
      assert.ok(inside(e, fit.width, fit.height), `step ${step}: ${w}x${h} -> ${fit.width}x${fit.height}`)
    }
  }
  assert.ok(offGrid > 350, `only ${offGrid} of 400 inputs were off the step grid`)
})

test('envelope fit searches past the near band when only far widths are legal', () => {
  // No width or area maximum: min 0.88 MP with heights capped at 512 needs a wide image.
  const e = envelopeFromSchema({
    width: { 'x-step': 16, 'x-min-pixels': 921600 },
    height: { maximum: 512 },
  })!
  const fit = fitEnvelope(e, 501, 1000)
  assert.deepEqual([fit.width, fit.height], [1808, 512])
  assert.ok(Number.isInteger(fit.width) && Number.isInteger(fit.height))
})

test('envelope fit floors the max height to the step before deriving the width range', () => {
  const e = envelopeFromSchema({
    width: { 'x-step': 16, 'x-min-pixels': 921600 },
    height: { maximum: 520 },
  })!
  const fit = fitEnvelope(e, 128, 4096)
  assert.deepEqual([fit.width, fit.height], [1808, 512])
})

// GPT Image 2.5-like envelope: up to 3:1.
const gpt = envelopeFromSchema({
  width: { minimum: 16, maximum: 3840, 'x-step': 16, 'x-min-pixels': 655360, 'x-max-pixels': 8294400, 'x-min-aspect': 1 / 3, 'x-max-aspect': 3 },
  height: { minimum: 16, maximum: 3840 },
})!

test('envelope frame edits trim a sliver but pad a shape far past the bound', () => {
  const sliver = planJob([3100, 1000], [3100, 1000], null, gpt)! as EditPlan
  assert.equal(sliver.mode, 'trim')
  const far = planJob([5000, 1000], [5000, 1000], null, gpt)! as EditPlan
  assert.equal(far.mode, 'pad')
  const [fw, fh] = planFinalSize(far)
  assert.ok(Math.abs(fw / fh - 5) < 0.02, `${fw}x${fh}`)
  assert.ok(inside(gpt as any, far.request[0], far.request[1]))
})

test('fixed edits preserve the full frame without buying the next tier', () => {
  const list = vectors.lists['nano-banana-3'] as Pair[]
  const content = { x: 0, y: 26, width: 1248, height: 780 }
  assert.deepEqual(planEdit(list, 1920, 1200), {
    request: [1248, 832], mode: 'pad', content, outputCrop: content,
  })
  assert.deepEqual(planFinalSize(planEdit(list, 2560, 1440)), [1344, 756])
})

test('padding preserves the saved tier even when two native choices share a short edge', () => {
  const levels = editLevels(vectors.lists['ideogram-45'], 840, 1600)
  const level = levelByTier(levels, 1440)!
  assert.deepEqual(level.request, [1440, 2560])
  assert.deepEqual(level.final, [1344, 2560])
})
