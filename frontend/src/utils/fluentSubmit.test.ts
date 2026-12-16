import test from 'node:test'
import assert from 'node:assert/strict'
import { DEFAULT_VARIETY, clampVariety, varietyBucket, effectiveWay, firstStage, promptVaries, promptWrites, stageTile, isPrepareFailureCode, isSubmissionCurrent, pollDelay, prepareBody, fallbackNotice, prepareErrorCode, prepareSettingsSig, readPending, shownKey, WORDS_AS_WRITTEN, programRunActions, shapePromptOptions, chosenWay, wayOptions, recordedWay, type PrepareInputs, type PromptOptionsContext } from './fluentSubmit.ts'

const saved = (extra: Record<string, any> = {}) => ({
  autoImprove: { enabled: true, instructions: '' },  // a new tool: Detail level High
  translate: { enabled: false, language: 'zh-Hans' },
  programChoices: { hair: { values: ['bob'] } },
  ...extra,
})
const ctx = (extra: Partial<PromptOptionsContext> = {}): PromptOptionsContext => ({
  llmUnconfigured: false,
  toolHasPrompt: true,
  unsupported: false,
  enhance: { model: 'flux', mode: 'text' },
  program: { enabled: true, choices: {} },
  ...extra,
})

test('no chat model: every run is Direct, whatever Detail level says', () => {
  assert.equal(effectiveWay({ raw: false, direct: false, llmUnconfigured: true }), 'direct')
  assert.equal(effectiveWay({ raw: true, direct: false, llmUnconfigured: true }), 'raw')
  const out = shapePromptOptions(saved({ translate: { enabled: true, language: 'fr' } }), ctx({ llmUnconfigured: true }))
  assert.equal(out.autoImprove.enabled, false, 'no per-image Enhance, so the backend never needs a model')
  assert.equal(out.program, undefined, 'no prepared program')
  assert.equal(out.translate.enabled, false)
  assert.equal(out.raw, undefined)
})

test('no chat model on a tool that cannot be prepared is still Direct', () => {
  const out = shapePromptOptions(saved(), ctx({ llmUnconfigured: true, unsupported: true }))
  assert.equal(out.autoImprove.enabled, false)
})

test('Direct sends no program, and is improved at Increase Detail', () => {
  const out = shapePromptOptions(saved({ direct: true, autoImprove: { enabled: true, level: 'fill' } }), ctx())
  assert.equal(out.direct, true)
  assert.equal(out.autoImprove.enabled, true)
  assert.equal(out.autoImprove.level, 'fill')
  assert.equal(out.program, undefined)
  assert.equal(out.loraTriggers, true)
})

test('Direct with Increase Detail off, or with no chat model, sends no Enhance', () => {
  const off = shapePromptOptions(saved({ direct: true, autoImprove: { enabled: false } }), ctx())
  assert.equal(off.autoImprove.enabled, false)
  const noModel = shapePromptOptions(saved({ direct: true }), ctx({ llmUnconfigured: true }))
  assert.equal(noModel.autoImprove.enabled, false)
})

test('Direct improves a prompt the tool cannot prepare too (an edit, a sound, H3), but not Ideogram JSON', () => {
  const out = shapePromptOptions(saved({ direct: true }), ctx({ unsupported: true }))
  assert.equal(out.autoImprove.enabled, true)
  const ideogram = shapePromptOptions(saved({ direct: true }), ctx({ unsupported: true, directDetail: false }))
  assert.equal(ideogram.autoImprove.enabled, false)
})

test('Raw goes untouched', () => {
  const out = shapePromptOptions(saved({ raw: true, translate: { enabled: true, language: 'fr' } }), ctx())
  assert.equal(out.raw, true)
  assert.equal(out.autoImprove.enabled, false)
  assert.equal(out.translate.enabled, false)
})

test('Fluent carries the program and the enhancer context', () => {
  const out = shapePromptOptions(saved(), ctx())
  assert.deepEqual(out.program, { enabled: true, choices: {} })
  assert.equal(out.autoImprove.enabled, true)
  assert.equal(out.autoImprove.model, 'flux')
  assert.equal(out.loraNotes, true)
})

test('a tool that cannot be prepared writes a fuller prompt even when Off was saved', () => {
  const out = shapePromptOptions(saved({ autoImprove: { enabled: false } }), ctx({ unsupported: true, program: undefined }))
  assert.equal(out.autoImprove.enabled, true)
})

test('tools without a prompt never enhance or translate', () => {
  const out = shapePromptOptions(saved({ translate: { enabled: true, language: 'fr' } }), ctx({ toolHasPrompt: false, unsupported: true }))
  assert.equal(out.autoImprove.enabled, false)
  assert.equal(out.translate.enabled, false)
})

test('prepare errors: only no response means the chat model is unreachable', () => {
  assert.equal(prepareErrorCode({ code: 'ECONNABORTED' }), 'llm_unavailable')
  assert.equal(prepareErrorCode({ response: { status: 500, data: { detail: 'Internal Server Error' } } }), undefined)
  assert.equal(prepareErrorCode({ response: { status: 502, data: {} } }), undefined)
  assert.equal(prepareErrorCode({ response: { status: 424, data: { detail: { code: 'llm_unavailable' } } } }), 'llm_unavailable')
  assert.equal(prepareErrorCode({ response: { status: 424, data: { detail: { code: 'llm_not_configured' } } } }), 'llm_not_configured')
})

test('a prompt that couldn’t be read says so quietly, by cause, with one action and never “nothing ran”', () => {
  for (const code of [undefined, 'prepare_timeout', 'program_failed']) {
    assert.deepEqual(fallbackNotice(code, 'Brand'), { head: WORDS_AS_WRITTEN, action: 'retry' })
  }
  assert.deepEqual(fallbackNotice('llm_unavailable', 'Brand'), { head: 'Can’t reach your AI', body: 'Using your words as written for now.', action: 'retry' })
  assert.deepEqual(fallbackNotice('llm_insufficient_balance', 'Brand'), { head: 'Your chat model has no balance left', body: 'Using your words as written for now.', action: 'settings' })
  assert.deepEqual(fallbackNotice('prompt_too_long', 'Brand'), { head: 'This prompt is too long to read', body: 'Using your words as written. Shorten it for variety.', action: 'none' })
  assert.equal(fallbackNotice('llm_not_configured', 'Brand').head, 'Brand needs AI')
  for (const code of ['prepare_timeout', 'llm_unavailable', 'llm_insufficient_balance', 'prompt_too_long', 'llm_not_configured']) {
    const n = fallbackNotice(code, 'Brand')
    assert.ok(!/nothing ran|turn it off|Direct/.test(`${n.head} ${n.body ?? ''}`), code)
  }
})

const world = {
  slots: [{ id: 'man', n: 1, kind: 'person' as const, label: 'Man', words: 'man' }],
  choices: [{ id: 'man', slot: 'man', kind: 'variants' as const, label: 'Man' }],
  states: {}, pools: {},
}
const run = { key: 'k1', version: 'slots-1', draws: [
  { id: 'man', value: 'tall man with a bob', about: 'man' }, { id: 'gone', value: 'x', about: 'gone' },
] }

test('Same draws, new seed only against the program the image used', () => {
  assert.equal(programRunActions(run, { key: 'k1', status: 'ready', world }).replay, true)
  const moved = programRunActions(run, { key: 'k2', status: 'ready', world })
  assert.equal(moved.replay, false)
  assert.ok(moved.reason)
  assert.equal(programRunActions(run, { key: 'k1', status: 'stale', world }).replay, false)
  assert.equal(programRunActions(run, { key: null, status: 'off', world }).replay, false)
  assert.equal(programRunActions({ draws: run.draws }, { key: 'k1', status: 'ready', world }).replay, false)
  // Pre-upgrade image (key = stable program key) replays in a scoped Fluent session with replayKey.
  assert.equal(programRunActions(run, { key: 'session-cache-1', replayKey: 'k1', status: 'ready', world }).replay, true)
  // Image from an earlier Fluent session replays in a later Fluent session when replay_key matches.
  const prevSessionRun = { ...run, key: 'session-cache-1', replay_key: 'k1' }
  assert.equal(programRunActions(prevSessionRun, { key: 'session-cache-2', replayKey: 'k1', status: 'ready', world }).replay, true)
  // Changed prompt/settings still reject replay even when both carry replay keys.
  const changed = programRunActions(prevSessionRun, { key: 'session-cache-2', replayKey: 'k2', status: 'ready', world })
  assert.equal(changed.replay, false)
  assert.equal(changed.reason, 'Your prompt has changed since this image was made.')
})

test('Use only for images made from slots, and only while the prompt is read and has a part', () => {
  assert.equal(programRunActions(run, { key: 'k2', status: 'ready', world }).use, true)
  assert.equal(programRunActions(run, { key: 'k1', status: 'stale', world }).use, false)
  // The old writer's images carry no slot version.
  assert.equal(programRunActions({ ...run, version: undefined }, { key: 'k1', status: 'ready', world }).use, false)
  assert.equal(programRunActions(run, { key: 'k1', status: 'ready', world: { ...world, choices: [] } }).use, false)
  // The slot's words changed since: nothing of it is in the prompt now.
  assert.equal(programRunActions(run, { key: 'k2', status: 'ready', world: { ...world, slots: [{ ...world.slots[0], words: 'old man' }] } }).use, false)
})

test('a program depends on the prompt and the tool only', () => {
  const inputs = (prompt: string, toolId = 't'): PrepareInputs => ({ toolId, prompt, projectId: 3 })
  assert.deepEqual(prepareBody(inputs('a <cat>'), { cache_only: true }), { tool_id: 't', prompt: 'a <cat>', project_id: 3, cache_only: true })
  assert.equal(prepareSettingsSig(inputs('a <cat>')), prepareSettingsSig(inputs('a <dog>')))
  assert.notEqual(prepareSettingsSig(inputs('a <cat>')), prepareSettingsSig(inputs('a <cat>', 'u')))
})

test('a slot the user chose to flesh out or vary is prepared with that choice', () => {
  const plain: PrepareInputs = { toolId: 't', prompt: 'a <cat>', projectId: 3 }
  const fleshed: PrepareInputs = { ...plain, modes: { cat: 'one' } }
  assert.deepEqual(prepareBody(fleshed), { tool_id: 't', prompt: 'a <cat>', project_id: 3, choices: { cat: { mode: 'one' } } })
  // the pools' own choices (with the mode in them) go as sent
  assert.deepEqual(prepareBody(fleshed, { choices: { cat: { mode: 'one', values: ['x'] } } }).choices, { cat: { mode: 'one', values: ['x'] } })
  assert.deepEqual(prepareBody({ ...plain, modes: {} }), prepareBody(plain))
  assert.notEqual(prepareSettingsSig(fleshed), prepareSettingsSig(plain))
  assert.equal(prepareSettingsSig({ ...plain, modes: {} }), prepareSettingsSig(plain))
  assert.equal(prepareSettingsSig({ ...plain, modes: { b: 'one', a: 'kind' } }), prepareSettingsSig({ ...plain, modes: { a: 'kind', b: 'one' } }))
})

test('attached elements go with a prepare, and a change prepares again', () => {
  const plain: PrepareInputs = { toolId: 't', prompt: 'a <cat>', projectId: 3 }
  const elements = { elements: [{ name: 'Old Wen', instructions: { fluent: 'Gray stubble; never young.' } }] }
  assert.deepEqual(prepareBody({ ...plain, elements }).element_context, elements)
  assert.deepEqual(prepareBody({ ...plain, elements: { elements: [] } }), prepareBody(plain))
  assert.notEqual(prepareSettingsSig({ ...plain, elements }), prepareSettingsSig(plain))
  assert.equal(prepareSettingsSig({ ...plain, elements: null }), prepareSettingsSig(plain))
})

test('a prompt too long or no balance says what to do, without mechanics', () => {
  const long = fallbackNotice('prompt_too_long', 'Brand')
  assert.equal(long.action, 'none')
  assert.match(long.head, /too long/)
  assert.doesNotMatch(`${long.head} ${long.body}`, /\d|character/)
  assert.equal(fallbackNotice('llm_insufficient_balance', 'Brand').action, 'settings')
  assert.ok(isPrepareFailureCode('prompt_too_long') && isPrepareFailureCode('llm_unavailable'))
  // A slot reading the chat model got wrong runs on the words as written, and can be tried again.
  assert.ok(isPrepareFailureCode('reader_failed'))
  assert.equal(fallbackNotice('reader_failed', 'Brand').action, 'retry')
  // The old writer's refusal is gone: no route answers it now.
  assert.ok(!isPrepareFailureCode('prepare_declined'))
  assert.ok(!isPrepareFailureCode('job_failed') && !isPrepareFailureCode(null))
})

test('a prepare names the program the editor shows, only when it was prepared under these settings', () => {
  const settings = prepareSettingsSig({ toolId: 'flux', prompt: '', projectId: null })
  const sig = JSON.stringify({ prompt: 'a <man>', settings })
  assert.equal(shownKey({ key: 'abc' }, sig, settings), 'abc')
  assert.equal(shownKey({ key: 'abc' }, sig, prepareSettingsSig({ toolId: 'sdxl', prompt: '', projectId: null })), null)
  assert.equal(shownKey(null, sig, settings), null)
  assert.equal(shownKey({ key: null }, sig, settings), null)
  assert.equal(shownKey({ key: 'abc' }, null, settings), null)
})

test('a looked-up prompt whose readings were kept from before an edit is sent to be checked', () => {
  // every slot ready (carried), but the edit not checked yet: reading, and nothing working
  assert.equal(readPending('ready', { reading: true, working: false }, false), true)
  assert.equal(readPending('ready', { reading: true, working: false }, true), false, 'its read already started')
  assert.equal(readPending('ready', { reading: true, working: true }, false), false, 'being checked or read now')
  assert.equal(readPending('ready', { reading: false, working: false }, false), false, 'checked and kept')
  assert.equal(readPending('stale', null, true), true)
  assert.equal(readPending('busy', { reading: true }, false), false)
})

test('looking again backs off to a slow poll and never stops while something is out', () => {
  assert.equal(pollDelay('reading', 0), 1200)
  assert.equal(pollDelay('reading', 10), 5000)
  assert.equal(pollDelay('reading', 10_000), 5000)
  assert.equal(pollDelay('pools', 0), 2000)
  assert.equal(pollDelay('pools', 59), 6000)
  assert.equal(pollDelay('pools', 10_000), 6000)
})

test('a run tile starts on the prompt step that will run', () => {
  assert.equal(firstStage({ varies: true, writes: true }), 'picking')
  assert.equal(firstStage({ varies: true, writes: false }), 'picking')
  assert.equal(firstStage({ varies: false, writes: true }), 'writing')
  assert.equal(firstStage({ varies: false, writes: false }), 'queued')
})

test('each step has its own words; nothing to do is the ordinary queued tile', () => {
  assert.deepEqual(stageTile('picking'), { label: 'Picking details…', status: 'enhancing' })
  assert.deepEqual(stageTile('writing'), { label: 'Writing your prompt…', status: 'enhancing' })
  assert.deepEqual(stageTile('queued'), { label: null, status: 'queued' })
})

test('a prompt varies when it has slots or lists, or is not read yet', () => {
  assert.equal(promptVaries('ready', { key: 'k' }), true)
  assert.equal(promptVaries('ready', { key: null }), false)
  assert.equal(promptVaries('stale', { key: null }), true)
  assert.equal(promptVaries('busy', null), true)
})

test('the chat model writes the prompt for a Detail level or a translation', () => {
  assert.equal(promptWrites({ autoImprove: { enabled: true } }), true)
  assert.equal(promptWrites({ autoImprove: { enabled: false }, translate: { enabled: true } }), true)
  assert.equal(promptWrites({ autoImprove: { enabled: false }, translate: { enabled: false } }), false)
  assert.equal(promptWrites(undefined), false)
})

test('variety clamps to [0, 1], quantizes prepareSettingsSig by bucket, and sends exact float in prepareBody', () => {
  assert.equal(DEFAULT_VARIETY, 0.55)
  assert.equal(clampVariety(undefined), 0.55)
  assert.equal(clampVariety(Number.NaN), 0.55)
  assert.equal(clampVariety(-0.4), 0)
  assert.equal(clampVariety(1.7), 1)
  assert.equal(clampVariety(0.65), 0.65)

  // Coarse buckets match backend thresholds (<0.125, <0.375, <0.675, <0.875)
  assert.equal(varietyBucket(0), 0)
  assert.equal(varietyBucket(0.1), 0)
  assert.equal(varietyBucket(0.25), 0.25)
  assert.equal(varietyBucket(0.45), 0.55)
  assert.equal(varietyBucket(0.55), 0.55)
  assert.equal(varietyBucket(0.65), 0.55)
  assert.equal(varietyBucket(0.8), 0.8)
  assert.equal(varietyBucket(0.95), 1)

  const plain: PrepareInputs = { toolId: 't', prompt: 'a <cat>', projectId: 3 }
  // Fine tweaks within the default bucket keep prepareSettingsSig identical (no unnecessary /prepare),
  // while prepareBody sends the exact continuous float.
  assert.equal(prepareSettingsSig({ ...plain, variety: 0.45 }), prepareSettingsSig(plain))
  assert.equal(prepareSettingsSig({ ...plain, variety: 0.55 }), prepareSettingsSig(plain))
  assert.equal(prepareSettingsSig({ ...plain, variety: 0.65 }), prepareSettingsSig(plain))
  assert.equal(prepareBody({ ...plain, variety: 0.65 }).variety, 0.65)
  assert.equal(prepareBody({ ...plain, variety: 1.5 }).variety, 1)
  // Crossing a write bucket changes prepareSettingsSig.
  assert.notEqual(prepareSettingsSig({ ...plain, variety: 0.0 }), prepareSettingsSig(plain))
  assert.notEqual(prepareSettingsSig({ ...plain, variety: 1.0 }), prepareSettingsSig(plain))
  assert.equal(prepareSettingsSig({ ...plain, variety: 0.9 }), prepareSettingsSig({ ...plain, variety: 1.0 }))
})

test('Fluent session scopeKey and inputImageCount flow into prepareBody, prepareSettingsSig, and shapePromptOptions', () => {
  const plain: PrepareInputs = { toolId: 't', prompt: 'a <cat>', projectId: 3 }
  const scoped: PrepareInputs = { ...plain, scopeKey: 'tab-1', inputImageCount: 2 }

  assert.equal(prepareBody(plain).scope_key, undefined)
  assert.equal(prepareBody(plain).input_image_count, undefined)
  assert.equal(prepareBody(scoped).scope_key, 'tab-1')
  assert.equal(prepareBody(scoped).input_image_count, 2)

  // Changing scopeKey or adding/removing input images changes prepareSettingsSig
  assert.notEqual(prepareSettingsSig(scoped), prepareSettingsSig(plain))
  assert.notEqual(prepareSettingsSig({ ...scoped, scopeKey: 'tab-2' }), prepareSettingsSig(scoped))
  assert.notEqual(prepareSettingsSig({ ...scoped, inputImageCount: 1 }), prepareSettingsSig(scoped))
  assert.equal(prepareSettingsSig({ ...plain, inputImageCount: 0 }), prepareSettingsSig(plain))

  // shapePromptOptions carries fluentScopeKey on non-raw runs (including Direct) and omits it on Raw
  const fluentOut = shapePromptOptions(saved(), ctx({ fluentScopeKey: 'tab-1' }))
  assert.equal(fluentOut.fluentScopeKey, 'tab-1')
  const directOut = shapePromptOptions(saved({ direct: true }), ctx({ fluentScopeKey: 'tab-1' }))
  assert.equal(directOut.fluentScopeKey, 'tab-1')
  const rawOut = shapePromptOptions(saved({ raw: true }), ctx({ fluentScopeKey: 'tab-1' }))
  assert.equal(rawOut.fluentScopeKey, undefined)
})

test('R15-3: isSubmissionCurrent blocks manual and forever submits after tab close, unmount, or profile switch', () => {
  const live = {
    unmounted: false,
    tabClosed: false,
    currentProfileId: 'default',
    ownerProfileId: 'default',
  }
  // Manual runs (foreverSessionId omitted)
  assert.equal(isSubmissionCurrent(live), true)
  assert.equal(isSubmissionCurrent({ ...live, tabClosed: true }), false)
  assert.equal(isSubmissionCurrent({ ...live, unmounted: true }), false)
  assert.equal(isSubmissionCurrent({ ...live, currentProfileId: 'other' }), false)

  // Forever runs must additionally match an active forever session
  assert.equal(isSubmissionCurrent({ ...live, foreverSessionId: 7, activeForeverMode: true, activeForeverSessionId: 7 }), true)
  assert.equal(isSubmissionCurrent({ ...live, foreverSessionId: 7, activeForeverMode: false, activeForeverSessionId: 7 }), false)
  assert.equal(isSubmissionCurrent({ ...live, foreverSessionId: 7, activeForeverMode: true, activeForeverSessionId: 8 }), false)
  assert.equal(isSubmissionCurrent({ ...live, tabClosed: true, foreverSessionId: 7, activeForeverMode: true, activeForeverSessionId: 7 }), false)
})

test('the chosen way round-trips through saved prompt options', () => {
  for (const way of ['fluent', 'direct', 'raw'] as const) {
    assert.equal(chosenWay({ ...saved(), direct: true, ...wayOptions(way) }), way)
  }
  assert.equal(chosenWay(undefined), 'fluent')
  assert.equal(recordedWay('direct'), 'direct')
  assert.equal(recordedWay(undefined), null)
  assert.equal(recordedWay('vary'), null)
})
