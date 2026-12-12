import assert from 'node:assert/strict'
import test from 'node:test'
import { extractParameters, resolveEffectiveTaskType, type PayloadBuilderConfig, type PayloadBuilderState } from './useJobPayloadBuilder.ts'

const config: PayloadBuilderConfig = {
  tool: {
    generator: 'test', model: 'test', task_type: 'text-to-image', task_types: ['text-to-image', 'image-to-image'],
    full_tool_id: 'test:edit',
    parameter_schema: { properties: { prompt: { type: 'string' }, input_images: { type: 'array', maxItems: 4 } } },
  },
  generatorInstanceId: 'test',
  autoDeleteDuration: 0,
}

function state(inputImages: PayloadBuilderState['globalPrefs']['inputImages'], elementImages: PayloadBuilderState['elementImages']): PayloadBuilderState {
  return {
    globalPrefs: { prompt: 'p', negative_prompt: '', folder_path: '', inputImages, inputVideos: [], inputAudios: [] },
    modelParams: {},
    videoImages: { startImage: null, endImage: null },
    maskDataUrl: null,
    elementImages,
    enabledLoras: [],
    inputImageWidth: 1024,
    inputImageHeight: 1024,
  }
}

test('Run sends the user’s images first, then the elements’ checked images', () => {
  const params = extractParameters(config, state([{ path: '/lib/9.png', mediaId: 9 }], [{ path: '/lib/2.png', mediaId: 2 }, { path: '/lib/3.png', mediaId: 3 }]))
  assert.deepEqual(params.input_images, ['/lib/9.png', '/lib/2.png', '/lib/3.png'])
  assert.deepEqual(params.input_media_ids, [9, 2, 3])
})

test('an element’s image alone makes it an image-to-image run', () => {
  assert.equal(resolveEffectiveTaskType(config, state([], [{ path: '/lib/2.png', mediaId: 2 }])), 'image-to-image')
  assert.equal(resolveEffectiveTaskType(config, state([], [])), 'text-to-image')
})

test('Elements alone use references only when supported, while an explicit edit keeps its target', () => {
  const tool = { ...config.tool, parameter_schema: { properties: {
    ...config.tool.parameter_schema!.properties, references_only: { type: 'boolean' },
  } } }
  const refs = [1, 2, 3].map(mediaId => ({ path: mediaId + '.png', mediaId }))
  const run = state([], refs)
  run.modelParams.references_only = false
  assert.equal(extractParameters(config, run).references_only, undefined)
  const params = extractParameters({ ...config, tool }, run)
  assert.equal(params.references_only, true)
  assert.deepEqual(params.input_media_ids, [1, 2, 3])
  assert.deepEqual(params.input_images, ['1.png', '2.png', '3.png'])
  run.globalPrefs.inputImages.push({ path: 'edit.png', mediaId: 4 })
  const edit = extractParameters({ ...config, tool }, run)
  assert.equal(edit.references_only, false)
  assert.deepEqual(edit.input_media_ids, [4, 1, 2, 3])
  run.modelParams.references_only = true
  assert.equal(extractParameters({ ...config, tool }, run).references_only, true)
})
