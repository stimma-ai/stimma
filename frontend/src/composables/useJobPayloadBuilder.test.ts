import assert from 'node:assert/strict'
import test from 'node:test'

import { lineageMediaId } from './useJobPayloadBuilder.ts'

// Tool View's prompt preparation keys its program by the inputs' library ids with this
// same lookup, so it must agree with a run for a frame grabbed from a library video.
test('a grabbed video frame stands for its source video', () => {
  assert.equal(lineageMediaId({ mediaId: 7 }), 7)
  assert.equal(lineageMediaId({ _videoSource: { mediaId: 42 } }), 42)
  assert.equal(lineageMediaId({ mediaId: 7, _videoSource: { mediaId: 42 } }), 7)
  assert.equal(lineageMediaId({}), undefined)
})

import { extractParameters, type PayloadBuilderConfig, type PayloadBuilderState } from './useJobPayloadBuilder.ts'

// A Nano Banana 3-like list: the same shapes at 1K, 2K and 4K.
const NB: [number, number][] = [
  [1024, 1024], [1248, 832], [832, 1248], [1344, 756], [756, 1344],
  [2048, 2048], [2496, 1664], [1664, 2496], [2720, 1530], [1530, 2720],
  [4096, 4096], [4992, 3328], [3328, 4992], [5440, 3060], [3060, 5440],
]

function sizedConfig(widthSchema: Record<string, any>, taskTypes = ['text-to-image', 'image-to-image']): PayloadBuilderConfig {
  return {
    tool: {
      generator: 't', model: 't', task_type: taskTypes[0], task_types: taskTypes, full_tool_id: 't:x',
      parameter_schema: { properties: { prompt: { type: 'string' }, input_images: { type: 'array' }, width: widthSchema, height: { type: 'integer' } } },
    },
    generatorInstanceId: 't',
    autoDeleteDuration: 0,
  }
}

function sizedState(width: number, height: number, images: PayloadBuilderState['globalPrefs']['inputImages'] = [], sizeFrame = false): PayloadBuilderState {
  return {
    globalPrefs: { prompt: 'p', negative_prompt: '', folder_path: '', inputImages: images, inputVideos: [], inputAudios: [] },
    modelParams: { width, height },
    videoImages: { startImage: null, endImage: null },
    maskDataUrl: null,
    enabledLoras: [],
    inputImageWidth: 0,
    inputImageHeight: 0,
    sizeFrame,
  }
}

for (const [w, h] of [[2048, 2048], [2720, 1530], [4992, 3328]]) {
  test(`a ${w}×${h} pick on a fixed-size list survives as itself`, () => {
    const params = extractParameters(sizedConfig({ 'x-allowed-dimensions': NB }), sizedState(w, h))
    assert.deepEqual([params.width, params.height], [w, h])
    assert.deepEqual(params._size_request, { target: [w, h], frame: false })
  })
}

test('an unlisted shape sends its target and the planned native pair', () => {
  const params = extractParameters(sizedConfig({ 'x-allowed-dimensions': NB }), sizedState(2048, 1536))
  assert.deepEqual(params._size_request, { target: [2048, 1536], frame: false })
  assert.ok(NB.some(([a, b]) => a === params.width && b === params.height))
})

test('the first image is the frame only when the size follows it', () => {
  const img = [{ path: '/lib/1.png', mediaId: 1, width: 1000, height: 1500 }]
  const follow = extractParameters(sizedConfig({ 'x-allowed-dimensions': NB }), sizedState(832, 1248, img, true))
  assert.deepEqual(follow._size_request, { target: [832, 1248], frame: true })
  assert.deepEqual([follow.width, follow.height], [832, 1248])
  const fixed = extractParameters(sizedConfig({ 'x-allowed-dimensions': NB }), sizedState(1344, 756, img, false))
  assert.deepEqual(fixed._size_request, { target: [1344, 756], frame: false })
  const noImage = extractParameters(sizedConfig({ 'x-allowed-dimensions': NB }), sizedState(1024, 1024, [], true))
  assert.equal(noImage._size_request.frame, false)
})

test('envelope tools send a size inside the envelope', () => {
  const env = { minimum: 256, maximum: 4096, 'x-step': 16, 'x-min-pixels': 655360, 'x-max-pixels': 8294400, 'x-min-aspect': 1 / 3, 'x-max-aspect': 3 }
  const params = extractParameters(sizedConfig(env), sizedState(6000, 4000))
  assert.ok(params.width * params.height <= 8294400)
  assert.deepEqual(params._size_request, { target: [6000, 4000], frame: false })
})

test('video snaps to the nearest pair and carries no size request', () => {
  const params = extractParameters(sizedConfig({ 'x-allowed-dimensions': [[1280, 720], [1920, 1080], [720, 1280]] }, ['text-to-video']), sizedState(1920, 1080))
  assert.deepEqual([params.width, params.height], [1920, 1080])
  assert.equal(params._size_request, undefined)
})

test('freeform tools carry no size request', () => {
  const params = extractParameters(sizedConfig({ minimum: 256, maximum: 2048 }), sizedState(1000, 700))
  assert.deepEqual([params.width, params.height], [1000, 700])
  assert.equal(params._size_request, undefined)
})
