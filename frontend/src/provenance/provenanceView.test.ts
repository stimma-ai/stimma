import assert from 'node:assert/strict'
import test from 'node:test'

import { buildProvenance, toPublicProvenance, type PublicProvenance } from '../utils/mediaProvenance.ts'
import { viewFromProvenance } from './fromProvenance.ts'
import { publishedThumbnails, viewFromPublished } from './fromPublished.ts'
import { branchStrip, buildRuns, indexSteps, type Branch } from './tree.ts'

const tools = [{ full_tool_id: 'acme:klein', name: 'Flux.2 Klein 9B' }, { full_tool_id: 'acme:turbo', name: 'Z-Image Turbo' }]

const media = {
  id: 23,
  width: 1216,
  height: 832,
  file_path: '/home/someone/library/gen_1.webp',
  file_format: 'webp',
  file_size: 312_000,
  created_date: '2026-10-12T10:00:00',
  generation_metadata: {
    task_type: 'image-to-image',
    tool_id: 'acme:klein',
    model: 'flux2-klein-9b',
    prompt: 'same harbor, blue hour',
    seed: 88,
    parameters: { generation_time: 6.68, loras: [{ lora: 'film-grain.safetensors', weight: 0.8 }, { lora: 'clean', weight: 1 }] },
    source_inputs: [{ media_id: 22, role: 'reference', preprocessor: 'depth', crop: { x: 0 } }],
    generated_at: '2026-10-12T10:00:00Z',
    lineage_trace: [
      { media_id: 22, task_type: 'text-to-image', tool_id: 'acme:turbo', model: 'z-image-turbo', prompt: 'a quiet harbor', parameters: { width: 1216, height: 832, seed: 4127 }, generated_at: '2026-10-12T09:00:00Z' },
    ],
  },
}

/** What the desktop backend does to a request: refs → opaque thumbnail keys. */
function publish(request: PublicProvenance) {
  const thumbnails: Record<string, string> = {}
  const keyFor = (ref: unknown) => {
    if (!ref) return undefined
    const key = `t${Object.keys(thumbnails).length}`
    thumbnails[key] = 'data:image/webp;base64,AAAA'
    return key
  }
  const steps = request.steps.map(step => ({
    ...step,
    inputs: step.inputs?.map(({ ref, previewRef, ...rest }) => ({ ...rest, thumb: keyFor(ref), preview: keyFor(previewRef) })),
    editSteps: step.editSteps?.map(({ ref, ...rest }) => ({ ...rest, thumb: keyFor(ref) })),
  }))
  return JSON.parse(JSON.stringify({ version: 3, file: request.file, steps, thumbnails }))
}

test('the app and the share page render the same rows for the same history', () => {
  const provenance = buildProvenance(media, { tools })
  const app = viewFromProvenance(provenance)
  const sidecar = publish(toPublicProvenance(provenance)!)
  const pub = viewFromPublished(sidecar)

  assert.equal(pub.steps.length, app.steps.length)
  pub.steps.forEach((step, i) => {
    const mine = app.steps[i]
    assert.equal(step.tool, mine.tool)
    assert.equal(step.icon, mine.icon)
    assert.equal(step.date, mine.date)
    assert.equal(step.prompt, mine.prompt)
    const strip = (rows: typeof step.facts) => rows.map(({ label, value, mono, truncate, valueClass }) => ({ label, value, mono, truncate, valueClass }))
    assert.deepEqual(strip(step.facts), strip(mine.facts))
    assert.deepEqual(step.inputs.map(x => [x.role, x.preprocessor, x.badges]), mine.inputs.map(x => [x.role, x.preprocessor, x.badges]))
  })
  // LoRA weight off the default reads accent in both.
  assert.equal(pub.steps[0].facts.find(f => f.value.startsWith('film-grain'))?.valueClass, 'text-accent-hi')
  // File facts: the same rows minus the name and the date.
  assert.deepEqual(pub.file.map(f => f.label), ['Format', 'Size', 'Resolution'])
  assert.deepEqual(pub.file, app.file.filter(f => ['format', 'size', 'resolution'].includes(f.key)))
  assert.equal(pub.steps[0].inputs[0].thumb, 't0')
})

test('v2 sidecars render (edit names, no icons or badges)', () => {
  const view = viewFromPublished({
    version: 2,
    steps: [{ tool: 'Image Editor', edits: ['Crop', 'Exposure'], inputs: [{ role: 'Reference', thumb: 't0' }] }],
    thumbnails: { t0: 'data:image/webp;base64,AAAA' },
  })
  assert.equal(view.steps[0].icon, null)
  assert.deepEqual(view.steps[0].editSteps.map(e => e.name), ['Crop', 'Exposure'])
  assert.deepEqual(view.steps[0].inputs[0].badges, [])
  assert.deepEqual(view.file, [])
})

test('garbage in a sidecar is dropped, not rendered', () => {
  assert.deepEqual(viewFromPublished(null), { steps: [], file: [] })
  assert.deepEqual(viewFromPublished('nope'), { steps: [], file: [] })
  const view = viewFromPublished({
    version: 3,
    steps: [
      { tool: '' },
      {
        tool: 'X',
        icon: '<svg onload=alert(1)>',
        facts: [{ label: 'Seed' }, { label: 'Steps', value: 20 }, 'junk'],
        inputs: [{ thumb: '../../etc/passwd', preview: 'javascript:alert(1)' }],
        editSteps: [{ label: 'Crop', thumb: 'https://example.com/x.png' }],
      },
    ],
  })
  assert.equal(view.steps.length, 1)
  const [step] = view.steps
  assert.equal(step.icon, null)
  assert.deepEqual(step.facts.map(f => [f.label, f.value]), [['Steps', '20']])
  assert.equal(step.inputs[0].role, 'Input')
  assert.equal(step.inputs[0].thumb, null)
  assert.equal(step.inputs[0].preview, null)
  assert.equal(step.editSteps[0].thumb, null)
})

test('only data-URI images are used as thumbnails', () => {
  assert.deepEqual(publishedThumbnails({
    thumbnails: {
      t0: 'data:image/webp;base64,AAAA',
      t1: 'https://tracker.example/pixel.gif',
      t2: 'data:text/html;base64,PHNjcmlwdD4=',
      evil: 'data:image/png;base64,AAAA',
    },
  }), { t0: 'data:image/webp;base64,AAAA' })
})

test('the share page shows the same prompt stages as the app: typed, filled in, improved', () => {
  const fluent = {
    ...media,
    generation_metadata: {
      ...media.generation_metadata,
      lineage_trace: [],
      prompt_metadata: { original_prompt: 'same harbor at <time of day>', auto_improve_enabled: true },
      prompt_program: {
        level: 'expand',
        draws: [{ id: 's1', value: 'blue hour', source: 'variant', about: 'time of day' }],
        view: { text: 'same harbor at blue hour', spans: [[15, 24, 's1']] },
      },
    },
  }
  const app = viewFromProvenance(buildProvenance(fluent, { tools })).steps[0]
  const pub = viewFromPublished(publish(toPublicProvenance(buildProvenance(fluent, { tools }))!)).steps[0]
  for (const step of [app, pub]) {
    assert.equal(step.originalPrompt, 'same harbor at <time of day>')
    assert.deepEqual(step.filledPrompt, [{ text: 'same harbor at ' }, { text: 'blue hour', kind: 'slot', from: 'time of day' }])
    assert.equal(step.detail, 'High detail')
    assert.equal(step.improved, true)
  }
  // A malformed piece drops the filled-in prompt rather than rendering part of it.
  const bad = viewFromPublished({ version: 3, steps: [{ tool: 'X', prompt: 'p', filledPrompt: [{ text: 'a' }, { kind: 'slot' }] }] })
  assert.equal(bad.steps[0].filledPrompt, null)
  assert.equal(bad.steps[0].improved, false)
})

// ---------------------------------------------------------------------------
// Histories that fork
// ---------------------------------------------------------------------------

type Entry = Record<string, unknown>
const made = (media_id: number, inputs: (number | Entry)[] = [], extra: Entry = {}): Entry => ({
  media_id, task_type: 'image-to-image', tool_id: 'acme:klein', prompt: `makes ${media_id}`,
  source_inputs: inputs.map(input => typeof input === 'number' ? { media_id: input, role: 'input_image' } : input), ...extra,
})
/** The item, then its trace oldest first, as the backend sends it. */
function history(own: Entry, ...trace: Entry[]) {
  const { media_id, ...meta } = own
  const { steps } = viewFromProvenance(buildProvenance({ id: media_id as number, generation_metadata: { ...meta, lineage_trace: trace } }, { tools }))
  const index = indexSteps(steps)
  return { index, steps, runs: buildRuns(steps, index) }
}
const strip = (branch: Branch, index: ReturnType<typeof indexSteps>) =>
  branchStrip(branch, index).map(item => 'more' in item ? `+${item.more}` : item.picture.stepId)
const ids = (run: { nodes: { step: { id?: string | null } }[] }) => run.nodes.map(node => node.step.id)

test('a straight history is one run, and each input is shown by the step below it', () => {
  const { runs } = history(made(3, [2]), made(1), made(2, [1]))
  assert.equal(runs.length, 1)
  assert.deepEqual(ids(runs[0]), ['3', '2', '1'])
  assert.deepEqual(runs[0].nodes.map(node => node.inputs.length), [0, 0, 0])
  assert.equal(runs[0].fork.length, 0)
})

test('an input the tool saw changed stays on its step', () => {
  const { runs } = history(made(2, [{ media_id: 1, role: 'start_image', crop: { x: 0 } }]), made(1))
  assert.deepEqual(ids(runs[0]), ['2', '1'])
  assert.equal(runs[0].nodes[0].inputs.length, 1)
})

test('several inputs fork, each named by its use, closed to their pictures', () => {
  const { runs, index } = history(
    made(9, [{ media_id: 5, role: 'input_video' }, { media_id: 7, role: 'input_video' }, { media_id: 8, role: 'input_video' }, { deleted: true, role: 'input_video' }]),
    made(1), made(2), made(3, [2]), made(4, [3]), made(5, [4]), // a line of four
    made(6), made(7, [{ media_id: 6, role: 'start_image' }, { media_id: 1, role: 'end_image' }]), // a fork of two
    made(8, [6, 7]), // and one that forks further than three pictures
  )
  const { fork } = runs[0]
  assert.equal(runs.length, 1)
  assert.deepEqual(fork.map(branch => branch.label), ['Clip 1', 'Clip 2', 'Clip 3', 'Clip 4'])
  assert.deepEqual(strip(fork[0], index), ['5', '+2', '2'])
  assert.deepEqual(strip(fork[1], index), ['7', '6', '1'])
  assert.deepEqual(strip(fork[2], index), ['8', '+3'])
  assert.equal(fork[3].step, null)
  assert.deepEqual(branchStrip(fork[3], index).map(item => 'picture' in item && item.picture.deleted), [true])
})

test('inputs with no history of their own stay as tiles', () => {
  const { runs } = history(made(3, [1, 2]))
  assert.equal(runs[0].fork.length, 0)
  assert.equal(runs[0].nodes[0].inputs.length, 2)
})

test('a closed branch made from several uploads counts them, and names none as its start', () => {
  const { runs, index } = history(made(9, [5, 6]), made(5, [1, 2, 3, 4]), made(6))
  assert.deepEqual(strip(runs[0].fork[0], index), ['5', '+4'])
})

test('steps past a deleted one follow on', () => {
  const { runs } = history(made(3, [{ deleted: true, role: 'start_image' }]), made(1), { deleted: true, task_type: 'image-to-image' })
  assert.deepEqual(ids(runs[0]), ['3', null, '1'])
})

test('a history that keeps reusing its last two pictures stays cheap to read', () => {
  const trace = Array.from({ length: 60 }, (_, i) => made(i + 1, i < 2 ? [] : [i, i - 1]))
  const { runs, index } = history(made(61, [60, 59]), ...trace)
  assert.deepEqual(strip(runs[0].fork[0], index), ['60', '+59'])
})

test('a remix is named on its own step at any depth, and never published', () => {
  const own = { id: 3, generation_metadata: { ...made(3, [2]), lineage_trace: [made(2, [], { inspired_by: { media_id: 1 } })] } }
  const provenance = buildProvenance(own, { tools })
  const view = viewFromProvenance(provenance)
  assert.deepEqual(view.steps.map(step => step.remixOf?.stepId ?? null), [null, '1'])
  assert.doesNotMatch(JSON.stringify(toPublicProvenance(provenance)), /inspired|remix/i)
})

test('the share page, whose steps carry no ids, keeps one line with its inputs', () => {
  const { steps } = viewFromPublished(publish(toPublicProvenance(buildProvenance(media, { tools }))!))
  const runs = buildRuns(steps, indexSteps(steps))
  assert.equal(runs.length, 1)
  assert.deepEqual(runs[0].nodes.map(node => node.inputs.length), steps.map(step => step.inputs.length))
})
