import { test } from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import {
  nearestAllowed, planCrop, planEdit, planFinalSize, planJob, fitEnvelope, envelopeFromSchema,
  type Pair,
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
