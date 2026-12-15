import assert from 'node:assert/strict'
import test from 'node:test'
import { parseGenerationConfig, hopCarriedParams } from './parseGenerationConfig.ts'

const baseOptions = {
  hasPrompt: true,
  hasFrameCount: false,
  hasDuration: true,
  hasResolution: false,
  hasVideoFrames: false,
}

test('restores duration for tools that expose a duration parameter', () => {
  const update = parseGenerationConfig({ duration: 8 }, baseOptions)

  assert.equal(update?.modelParams.duration, 8)
})

test('does not transfer duration to tools without a duration parameter', () => {
  const update = parseGenerationConfig(
    { duration: 8 },
    { ...baseOptions, hasDuration: false },
  )

  assert.equal(update?.modelParams.duration, undefined)
})

test('a tool hop keeps the outpaint expand edges the target tool also declares', () => {
  const update = parseGenerationConfig(
    { carried_params: { expand_top_pct: 30, expand_left_pct: 10, steps: 50 } },
    { ...baseOptions, paramNames: ['expand_top_pct', 'expand_bottom_pct', 'expand_left_pct', 'expand_right_pct', 'steps'] },
  )

  assert.equal(update?.modelParams.expand_top_pct, 30)
  assert.equal(update?.modelParams.expand_left_pct, 10)
  assert.equal(update?.modelParams.steps, undefined)
})

test('a tool hop drops carried params the target tool does not declare', () => {
  const update = parseGenerationConfig(
    { carried_params: { expand_top_pct: 30 } },
    { ...baseOptions, paramNames: ['prompt'] },
  )

  assert.equal(update?.modelParams.expand_top_pct, undefined)
})

test('a tool hop packs only the expand edges the source tool declares', () => {
  const carried = hopCarriedParams(
    ['expand_top_pct', 'expand_bottom_pct', 'steps'],
    { expand_top_pct: 30, expand_bottom_pct: 0, expand_left_pct: 5, steps: 50 },
  )

  assert.deepEqual(carried, { expand_top_pct: 30, expand_bottom_pct: 0 })
})
