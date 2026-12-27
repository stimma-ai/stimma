import assert from 'node:assert/strict'
import test from 'node:test'

import {
  buildProvenance,
  fileFacts,
  formatLoraWeight,
  formatParamLabel,
  formatParamValue,
  formatSourceRole,
  looksLikeAbsolutePath,
  paramFacts,
  parseGenerationMetadata,
  publicStepCount,
  stepParameters,
  toPublicProvenance,
} from './mediaProvenance.ts'

const tools = [{ full_tool_id: 'acme:flux-pro', name: 'Flux 2 Pro' }]

function generated(overrides: Record<string, unknown> = {}) {
  return {
    id: 42,
    width: 1024,
    height: 768,
    file_path: '/home/someone/library/out.png',
    file_format: 'png',
    file_size: 2048,
    generation_metadata: JSON.stringify({
      version: 3,
      source: 'stimma',
      task_type: 'image-to-image',
      tool_id: 'acme:flux-pro',
      model: 'flux-2-pro',
      prompt: 'a lighthouse at dusk',
      negative_prompt: 'blurry',
      prompt_metadata: { original_prompt: 'a {lighthouse|windmill} at dusk' },
      seed: 1234,
      parameters: {
        width: 1024,
        height: 768,
        cfg: 3.5,
        guidance: 2.333333,
        steps: 28,
        generation_time: 4.2,
        mask_path: '/home/someone/masks/m.png',
        input_media_ids: [7],
        loras: [{ lora: 'styles/film-grain.safetensors', weight: 0.8 }],
        post_processing_chain: [{ kind: 'filter', filter_id: 'sepia' }, { kind: 'tool', tool_id: 'acme:upscale-x' }],
      },
      source_inputs: [
        { media_id: 7, file_path: '/home/someone/library/in.png', role: 'reference', preprocessor: 'canny', preprocessor_params: { low: 100, high: 200 }, paint_layer: 'layer.png', flip: { horizontal: true } },
        { file_path: 'C:\\Users\\someone\\pic.png', role: 'start_image' },
      ],
      generated_at: '2026-10-01T12:00:00',
      lineage_trace: [
        { media_id: 1, task_type: 'text-to-image', tool_id: 'acme:flux-pro', prompt: 'oldest', generated_at: '2026-09-01T00:00:00Z' },
        { media_id: 7, task_type: 'image-to-image', tool_id: 'builtin:stimma:image-editor', parameters: { stack: [{ class: 'crop', label: 'Crop', exec: { kind: 'crop' } }, { class: 'patch', label: 'Repaint', exec: { kind: 'tool', tool_id: 'acme:flux-pro', task_type: 'inpaint-image' }, operation: 'repaint', reference_images: [{ media_id: 3, file_hash: 'abc123', filename: 'gen_ref.png' }] }] }, generated_at: '2026-09-15T00:00:00Z' },
      ],
      flow_id: 9,
    }),
    ...overrides,
  }
}

test('parses string and object metadata, rejects garbage', () => {
  assert.deepEqual(parseGenerationMetadata('{"a":1}'), { a: 1 })
  assert.deepEqual(parseGenerationMetadata({ a: 1 }), { a: 1 })
  assert.equal(parseGenerationMetadata('{not json'), null)
  assert.equal(parseGenerationMetadata('[1,2]'), null)
  assert.equal(parseGenerationMetadata(null), null)
})

test('seed is lifted into parameters without overriding a recorded one', () => {
  assert.equal(stepParameters({ seed: 5 }).seed, 5)
  assert.equal(stepParameters({ seed: 5, parameters: { seed: 9 } }).seed, 9)
  assert.equal(stepParameters({ seed: null }).seed, undefined)
})

test('steps are newest first: own step, then lineage_trace reversed', () => {
  const p = buildProvenance(generated(), { tools })
  assert.deepEqual(p.steps.map(s => s.mediaId), [42, 7, 1])
  assert.equal(p.steps[0].tool, 'Flux 2 Pro')
  assert.equal(p.steps[1].tool, 'Image Editor')
  assert.deepEqual(p.steps[1].edits, ['Repaint', 'Crop'])
  assert.equal(p.steps[1].editSteps[0].note, '')
  assert.deepEqual(p.steps[1].editSteps[0].ref, { mediaId: 3, hash: 'abc123' })
  assert.equal(p.steps[1].editSteps[1].ref, null)
  assert.equal(p.steps[2].prompt, 'oldest')
  assert.equal(p.steps[0].date, '2026-10-01T12:00:00.000Z')
})

test('own step: facts, loras, inputs, original prompt, chain and settings', () => {
  const p = buildProvenance(generated(), { tools, filterLabel: id => id.toUpperCase() })
  const step = p.steps[0]
  const facts = Object.fromEntries(step.facts.map(f => [f.label, f.value]))
  assert.equal(facts.Model, 'flux-2-pro')
  assert.equal(facts.Seed, '1234')
  assert.equal(facts.CFG, '3.50')
  assert.equal(facts.Guidance, '2.33')
  assert.equal(facts['Generation time'], '4.2s')
  assert.equal(facts.Size, undefined, 'own size repeats the file resolution')
  assert.equal(facts['Input media ids'], undefined, 'media references are inputs, not facts')
  assert.deepEqual(step.loras, [{ name: 'film-grain', weight: 0.8 }])
  assert.equal(step.inputs[0].roleLabel, 'Reference')
  assert.equal(step.inputs[0].preprocessorLabel, 'Canny (100-200)')
  assert.deepEqual(step.inputs[0].marks, ['Painted', 'Flip H'])
  assert.equal(step.icon, 'image-to-image')
  assert.equal(step.inputs[1].roleLabel, 'Start frame')
  assert.equal(step.originalPrompt, 'a {lighthouse|windmill} at dusk')
  assert.deepEqual(step.postProcessing, ['SEPIA', 'Upscale X'])
  assert.equal(step.settings?.toolId, 'acme:flux-pro')
  assert.equal(step.settings?.parameters.seed, 1234)
  assert.deepEqual(p.flow, null, 'flow origin only for source=flow')
})

test('flow origin is read from flow-made media', () => {
  const p = buildProvenance({ id: 1, generation_metadata: { source: 'flow', flow_id: 3, phase_path: ['Look', 'Hero'] } })
  assert.deepEqual(p.flow, { flowId: 3, equationKey: null, phasePath: ['Look', 'Hero'] })
})

test('regression: imported LoRAs without a numeric weight never crash', () => {
  const media = {
    id: 5,
    raw_metadata: 'Steps: 20, Sampler: Euler',
    generation_metadata: {
      source: 'external',
      prompt: 'a cat',
      loras: [{ name: 'detail' }, { name: 'style', weight: '0.6' }, { name: 'odd', weight: null }],
    },
  }
  const p = buildProvenance(media)
  assert.equal(p.imported, true)
  assert.equal(p.steps[0].tool, 'Imported')
  assert.deepEqual(p.steps[0].loras, [
    { name: 'detail', weight: null },
    { name: 'style', weight: 0.6 },
    { name: 'odd', weight: null },
  ])
  assert.equal(p.steps[0].rawMetadata, 'Steps: 20, Sampler: Euler')
  assert.equal(formatLoraWeight(undefined), '')
  assert.equal(formatLoraWeight('abc'), '')
  assert.equal(formatLoraWeight(1), '1.0')
  assert.equal(formatLoraWeight(0.75), '0.75')
})

test('plain files read as a single imported step', () => {
  const p = buildProvenance({ id: 3, extracted_prompt: 'from exif', width: 10, height: 10 })
  assert.equal(p.raw, true)
  assert.equal(p.steps.length, 1)
  assert.equal(p.steps[0].prompt, 'from exif')
  assert.deepEqual(p.steps[0].facts, [])
})

test('labels are sentence case; values formatted once', () => {
  assert.equal(formatParamLabel('aspect_ratio'), 'Aspect ratio')
  assert.equal(formatParamLabel('clipSkip'), 'Clip skip')
  assert.equal(formatParamLabel('cfg'), 'CFG')
  assert.equal(formatParamValue('padding_percent', 0.25), '25%')
  assert.equal(formatParamValue('scale', 2), '2\u00d7')
  assert.equal(formatParamValue('method', 'rembg_ai'), 'AI (rembg)')
  assert.equal(formatParamValue('enabled', true), 'Yes')
  assert.equal(formatSourceRole('end_image'), 'End frame')
  assert.equal(formatSourceRole(null), 'Input')
  assert.equal(formatSourceRole('style_reference'), 'Style reference')
  const facts = paramFacts({ input_width: 512, input_height: 512, output_width: 1024, output_height: 1024 })
  assert.deepEqual(facts.map(f => f.label), ['Input size', 'Output size'])
})

test('file facts name sets and use the shared duration format', () => {
  const facts = Object.fromEntries(fileFacts({
    file_path: 'C:\\lib\\collection.stimmaset.json', file_format: 'stimmaset.json', duration: 75, file_size: 3 * 1024 * 1024,
  }).map(f => [f.label, f.value]))
  assert.equal(facts.Name, 'collection.stimmaset.json')
  assert.equal(facts.Format, 'Set')
  assert.equal(facts.Duration, '1:15')
  assert.equal(facts.Size, '3.0 MB')
})

test('public provenance matches the v3 request contract', () => {
  const pub = toPublicProvenance(buildProvenance(generated(), { tools }))
  assert.ok(pub)
  assert.equal(pub.version, 3)
  assert.equal(publicStepCount(pub), 3)
  const [own] = pub.steps
  assert.equal(own.tool, 'Flux 2 Pro')
  assert.equal(own.icon, 'image-to-image')
  assert.equal(own.model, 'flux-2-pro')
  assert.equal(own.prompt, 'a lighthouse at dusk')
  assert.equal(own.negativePrompt, 'blurry')
  assert.equal(own.originalPrompt, 'a {lighthouse|windmill} at dusk')
  assert.deepEqual(own.loras, [{ name: 'film-grain', weight: 0.8 }])
  // Only inputs that resolve to library media are referenced; no paths. The
  // preprocessor and prep marks travel as labels.
  assert.deepEqual(own.inputs, [{
    role: 'Reference',
    ref: { mediaId: 7, hash: null },
    badges: ['Painted', 'Flip H'],
    preprocessor: 'Canny (100-200)',
  }])
  assert.ok(own.facts?.some(f => f.label === 'Seed' && f.value === '1234'))
  assert.ok(own.facts?.some(f => f.label === 'Post-processing'))
  assert.ok(!own.facts?.some(f => f.label === 'Model'), 'model is its own field')
  // The editor step: edit steps with the reference image's ref, plus v2 names.
  assert.deepEqual(pub.steps[1].editSteps, [
    { label: 'Repaint', ref: { mediaId: 3, hash: 'abc123' } },
    { label: 'Crop' },
  ])
  assert.deepEqual(pub.steps[1].edits, ['Repaint', 'Crop'])
  assert.equal(pub.steps[2].icon, 'text-to-image')
  // File facts say what the file is, never its name.
  assert.deepEqual(pub.file, [
    { label: 'Format', value: 'PNG' },
    { label: 'Size', value: '2.0 KB' },
    { label: 'Resolution', value: '1024 × 768' },
  ])
  const allowedStep = new Set(['tool', 'icon', 'model', 'date', 'prompt', 'negativePrompt', 'originalPrompt', 'facts', 'loras', 'inputs', 'editSteps', 'edits'])
  const allowedInput = new Set(['role', 'ref', 'badges', 'preprocessor', 'previewRef'])
  for (const step of pub.steps) {
    for (const key of Object.keys(step)) assert.ok(allowedStep.has(key), `unexpected field ${key}`)
    for (const input of step.inputs || []) {
      for (const key of Object.keys(input)) assert.ok(allowedInput.has(key), `unexpected input field ${key}`)
    }
  }
  assert.deepEqual(Object.keys(pub).sort(), ['file', 'steps', 'version'])
})

test('ids and hashes appear only inside refs', () => {
  const pub = toPublicProvenance(buildProvenance(generated(), { tools }))
  const outsideRefs = JSON.stringify(pub, (key, value) => (key === 'ref' || key === 'previewRef' ? undefined : value))
  for (const needle of ['abc123', 'mediaId', 'hash', 'out.png', 'gen_']) {
    assert.ok(!outsideRefs.includes(needle), `leaked ${needle}: ${outsideRefs}`)
  }
})

test('public provenance never carries absolute paths', () => {
  const media = generated()
  const meta = JSON.parse(media.generation_metadata)
  meta.parameters.output_dir = 'outputs'
  meta.parameters.note = '/Users/someone/secret/thing.png'
  meta.parameters.win = 'C:\\Users\\someone\\x.png'
  meta.parameters.share = '\\\\server\\share\\x.png'
  meta.parameters.uri = 'file:///home/someone/x.png'
  meta.lineage_trace[0].prompt = 'see /home/someone/refs/a.png'
  const pub = toPublicProvenance(buildProvenance({ ...media, generation_metadata: meta }, { tools }))
  const text = JSON.stringify(pub)
  for (const needle of ['/home/', '/Users/', 'C:\\\\', '\\\\\\\\server', 'file://', 'someone', 'mask_path', 'outputs']) {
    assert.ok(!text.includes(needle), `leaked ${needle}: ${text}`)
  }
  assert.equal(pub?.steps[2].prompt, undefined, 'a prompt holding a path is dropped')
  assert.ok(looksLikeAbsolutePath('/home/x'))
  assert.ok(!looksLikeAbsolutePath('16:9 aspect, 1/2 scale'))
})

test('nothing meaningful publishes null', () => {
  assert.equal(toPublicProvenance(buildProvenance({ id: 1, width: 5, height: 5 })), null)
  assert.equal(toPublicProvenance(buildProvenance(null)), null)
  assert.equal(publicStepCount(null), 0)
  const withPrompt = toPublicProvenance(buildProvenance({ id: 1, extracted_prompt: 'hello' }))
  assert.equal(withPrompt?.steps[0].tool, 'Imported')
})

test('public strings are capped', () => {
  const long = 'x'.repeat(9000)
  const pub = toPublicProvenance(buildProvenance({ id: 1, generation_metadata: { tool_id: 'a:b', prompt: long, parameters: { note: 'y'.repeat(500) } } }))
  assert.equal(pub?.steps[0].prompt?.length, 8000)
  assert.equal(pub?.steps[0].facts?.[0].value.length, 200)
})

test('steps with no tool page offer no "use these settings"', () => {
  for (const tool_id of ['video_program', 'scalable_image', 'stimma:assistant-edit']) {
    const p = buildProvenance({ id: 1, generation_metadata: { source: 'stimma', task_type: tool_id, tool_id, parameters: { pace: 1 } } }, { tools })
    assert.equal(p.steps[0].settings, null, tool_id)
  }
})

test('editor and agent-edit steps offer no "use these settings"', () => {
  const p = buildProvenance(generated(), { tools })
  assert.ok(p.steps[0].settings)
  assert.equal(p.steps[1].settings, null)
  const agent = buildProvenance({ id: 2, generation_metadata: { task_type: 'agent_edit', tool_id: 'a:b', source_inputs: [{ media_id: 1, role: 'source_image' }] } })
  assert.equal(agent.steps[0].tool, 'Edited by agent')
  assert.equal(agent.steps[0].settings, null)
  const composed = buildProvenance({ id: 3, generation_metadata: { task_type: 'agent_compose', tool_id: 'a:b' } })
  assert.equal(composed.steps[0].settings, null)
})

test('a print reads "Print", lists its own values but not its render internals, and has no tool to reopen', () => {
  const prov = buildProvenance({
    id: 70,
    generation_metadata: {
      tool_id: 'scalable_image',
      task_type: 'scalable_image',
      seed: 0,
      parameters: { t: 0, program_name: 'thank_you_card', dpi: 150, message: 'Thank you' },
    },
  })
  assert.equal(prov.steps[0].tool, 'Print')
  const keys = prov.steps[0].facts.map(f => f.key)
  assert.ok(keys.includes('message') && keys.includes('seed'))
  for (const internal of ['t', 'program_name', 'dpi']) assert.ok(!keys.includes(internal), internal)
  assert.equal(prov.steps[0].settings, null)
})

test('an agent edit of one file reads "Edited by agent"', () => {
  const prov = buildProvenance({
    id: 60,
    generation_metadata: {
      task_type: 'agent_edit',
      source: 'agent_v2_run_code',
      source_inputs: [{ media_id: 7, role: 'source_image' }],
      lineage_trace: [{ media_id: 7, task_type: 'text-to-image' }],
    },
  }, { tools })
  assert.equal(prov.steps[0].tool, 'Edited by agent')
  assert.equal(prov.steps.length, 2)
})

test('an old agent edit with no inputs reads "Made by agent"', () => {
  const prov = buildProvenance({ id: 61, generation_metadata: { task_type: 'agent_edit', source: 'agent_v2_run_code' } }, { tools })
  assert.equal(prov.steps[0].tool, 'Made by agent')
})

test('an agent composition lists its inputs in one step', () => {
  const prov = buildProvenance({
    id: 62,
    generation_metadata: {
      task_type: 'agent_compose',
      source: 'agent_v2_run_code',
      source_inputs: [{ media_id: 1, role: 'image' }, { media_id: 2, role: 'image' }, { media_id: 3, role: 'input_audio' }],
      lineage_trace: [],
    },
  }, { tools })
  assert.equal(prov.steps.length, 1)
  assert.equal(prov.steps[0].tool, 'Made by agent')
  assert.deepEqual(prov.steps[0].inputs.map(i => i.mediaId), [1, 2, 3])
})

test('a file the agent made from nothing reads "Made by agent"; other code files keep their label', () => {
  const agent = buildProvenance({ id: 63, generation_metadata: { task_type: 'code', source: 'agent_v2_run_code' } }, { tools })
  assert.equal(agent.steps[0].tool, 'Made by agent')
  const other = buildProvenance({ id: 64, generation_metadata: { task_type: 'code', source: 'stimma' } }, { tools })
  assert.equal(other.steps[0].tool, 'Code')
})

test('a video stitched in agent code lists its clips, in order, as inputs', () => {
  const prov = buildProvenance({
    id: 90,
    generation_metadata: {
      task_type: 'video-stitch',
      source: 'agent_v2_run_code',
      source_inputs: [{ media_id: 11, role: 'clip' }, { media_id: 12, role: 'clip' }, { media_id: 13, role: 'input_audio' }],
      lineage_trace: [{ media_id: 11, task_type: 'text-to-video' }, { media_id: 12, task_type: 'text-to-video' }],
    },
  }, { tools })
  const own = prov.steps[0]
  assert.equal(own.tool, 'Video stitch')
  assert.equal(prov.imported, false)
  assert.deepEqual(own.inputs.map(i => [i.mediaId, i.roleLabel]), [[11, 'Clip'], [12, 'Clip'], [13, 'Input audio']])
  assert.equal(own.settings, null)
})

function fluentImage(run: Record<string, unknown>, meta: Record<string, unknown> = {}) {
  return {
    id: 50,
    generation_metadata: {
      version: 3, source: 'stimma', task_type: 'text-to-image', tool_id: 'acme:flux-pro',
      prompt: 'A woman in thin-rimmed glasses sits on a window seat, golden light.',
      prompt_metadata: { original_prompt: 'a woman in <glasses> on a {couch|window seat}', auto_improve_enabled: true },
      prompt_program: run,
      ...meta,
    },
  }
}

const FILLED = 'a woman in thin-rimmed glasses on a window seat'
const FLUENT_RUN = {
  version: 'slots-3', level: 'expand',
  draws: [
    { id: 's1', value: 'thin-rimmed glasses', source: 'variant', about: 'glasses' },
    { id: 'l1', value: 'window seat', source: 'list', label: '{couch|window seat}' },
  ],
  view: { text: FILLED, spans: [[11, 30, 's1'], [36, 47, 'l1']] },
}

test('a Fluent image: the filled-in prompt with each value marked, and its detail level', () => {
  const [own] = buildProvenance(fluentImage(FLUENT_RUN), { tools }).steps
  assert.deepEqual(own.filledPrompt, [
    { text: 'a woman in ' },
    { text: 'thin-rimmed glasses', kind: 'slot', from: 'glasses' },
    { text: ' on a ' },
    { text: 'window seat', kind: 'list', from: '{couch|window seat}' },
  ])
  assert.equal(own.detail, 'High detail')
  assert.equal(own.improved, true)
  assert.equal(own.originalPrompt, 'a woman in <glasses> on a {couch|window seat}')

  // The judge's rolls: the one whose image this is.
  const rolled = buildProvenance(fluentImage({ ...FLUENT_RUN, level: 'fill', fix: { chosen: 0, rounds: [
    { text: FILLED, spans: [[11, 30, 's1'], [36, 47, 'l1']], values: { s1: 'thin-rimmed glasses' } },
    { text: 'a woman in gold aviators on a window seat', spans: [[11, 24, 's1'], [30, 41, 'l1']], values: { s1: 'gold aviators' } },
  ] } }), { tools }).steps[0]
  assert.equal(rolled.filledPrompt?.map(p => p.text).join(''), FILLED)
  assert.equal(rolled.detail, 'Medium detail')
})

test('Direct runs fill in plain text; classic Enhance has nothing filled but is improved', () => {
  const direct = buildProvenance(fluentImage({}, { prompt_program: undefined, prompt_direct: { filled: FILLED, level: 'fill' } }), { tools }).steps[0]
  assert.deepEqual(direct.filledPrompt, [{ text: FILLED }])
  assert.equal(direct.detail, 'Medium detail')
  const classic = buildProvenance(fluentImage({}, { prompt_program: undefined }), { tools }).steps[0]
  assert.equal(classic.filledPrompt, null)
  assert.equal(classic.detail, null)
  assert.equal(classic.improved, true)
  const raw = buildProvenance(generated(), { tools }).steps[0]
  assert.equal(raw.filledPrompt, null)
  assert.equal(raw.improved, false)
})

test('public provenance carries the filled-in prompt, never a path in it', () => {
  const [own] = toPublicProvenance(buildProvenance(fluentImage(FLUENT_RUN), { tools }))!.steps
  assert.deepEqual(own.filledPrompt, buildProvenance(fluentImage(FLUENT_RUN), { tools }).steps[0].filledPrompt)
  assert.equal(own.detail, 'High detail')
  assert.equal(own.improved, true)
  const pathy = { ...FLUENT_RUN, view: { text: 'a woman in /home/someone/x.png', spans: [] } }
  assert.equal(toPublicProvenance(buildProvenance(fluentImage(pathy), { tools }))!.steps[0].filledPrompt, undefined)
  assert.equal(toPublicProvenance(buildProvenance(generated(), { tools }))!.steps[0].improved, undefined)
})
