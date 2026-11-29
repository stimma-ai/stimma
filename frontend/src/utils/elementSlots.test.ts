import test from 'node:test'
import assert from 'node:assert/strict'
import {
  checkedRefs, elementOwnedLoraPaths, observeLoraEdits, planCheck, renderGuidance, shortCaptions, syncElementLoras,
  withoutElementInputs, withoutElements, keepOwnedLoraRows, restoredLoraRows, handoffHolds,
} from './elementSlots.ts'

const ref = (id: number, key = `k${id}`, el = 1, pinned = false) => ({ element_asset_id: el, member_key: key, media_id: id, file_path: `/lib/${id}.png`, pinned })
const members = (entries: Record<number, string[]>) => new Map(Object.entries(entries).map(([id, keys]) => [Number(id), new Set(keys)]))
const keys = (refs: { element_asset_id: number; member_key: string; pinned: boolean }[]) => refs.map(r => `${r.element_asset_id}:${r.member_key}${r.pinned ? '*' : ''}`)

test('checks go first, then the element’s picks, element by element', () => {
  const out = checkedRefs({
    attached: [1, 2],
    choices: [{ element_asset_id: 2, key: 'b', state: 'on' }, { element_asset_id: 1, key: 'x', state: 'off' }],
    members: members({ 1: ['x', 'y', 'z'], 2: ['a', 'b'] }),
    selected: [ref(1, 'x'), ref(2, 'y'), ref(3, 'a', 2), ref(4, 'b', 2, true)],
    cap: 2,
  })
  // The unchecked pick is gone at once; the check takes its room first; the least relevant pick (the last) doesn't fit.
  assert.deepEqual(keys(out), ['1:y', '2:b*'])
})

test('a check at the limit bumps the element’s own least relevant pick; only checks left: it doesn’t take', () => {
  const checked = [
    { element_asset_id: 1, member_key: 'a', pinned: false },
    { element_asset_id: 1, member_key: 'b', pinned: false },
    { element_asset_id: 2, member_key: 'c', pinned: false },
  ]
  assert.deepEqual(planCheck({ assetId: 1, checked, userCount: 1, max: 4 }), { ok: true, bump: checked[1] })
  assert.deepEqual(planCheck({ assetId: 3, checked, userCount: 1, max: 4 }), { ok: true, bump: checked[2] })
  assert.deepEqual(planCheck({ assetId: 1, checked: checked.slice(0, 1), userCount: 1, max: 4 }), { ok: true, bump: null })
  const mine = checked.map(c => ({ ...c, pinned: true }))
  assert.deepEqual(planCheck({ assetId: 1, checked: mine, userCount: 1, max: 4 }), { ok: false })
  // The user's own images are never bumped either.
  assert.deepEqual(planCheck({ assetId: 1, checked: [], userCount: 4, max: 4 }), { ok: false })
  // A bumped pick stays off until the next plan.
  const out = checkedRefs({ attached: [1], choices: [], members: members({ 1: ['a', 'b'] }), selected: [ref(1, 'a'), ref(2, 'b')], cap: 4, bumped: new Set(['1:b']) })
  assert.deepEqual(keys(out), ['1:a'])
})

test('element LoRAs: appended once, the user’s weight and off are kept, removed isn’t put back', () => {
  const user = { lora: 'style.safetensors', weight: 0.6, enabled: true }
  const wen = { element_asset_id: 1, lora_key: 'wen', path: 'wen.safetensors', weight: 0.8 }
  const on = syncElementLoras([user], [], [wen], [1])
  assert.deepEqual(on.list, [user, { lora: 'wen.safetensors', weight: 0.8, enabled: true }])
  assert.deepEqual(elementOwnedLoraPaths(on.tracked), new Set(['wen.safetensors']))
  // The user turns it down and off: remembered, and a new plan doesn't undo it.
  const edited = [user, { lora: 'wen.safetensors', weight: 0.5, enabled: false }]
  const tracked = observeLoraEdits(edited, on.tracked)!
  assert.deepEqual(tracked[0], { ...on.tracked[0], weight: 0.5, off: true })
  const again = syncElementLoras(edited, tracked, [], [1])
  assert.deepEqual(again.list, edited)
  // Removed from the list: not put back.
  const removed = observeLoraEdits([user], on.tracked)!
  assert.equal(removed[0].removed, true)
  assert.deepEqual(syncElementLoras([user], removed, [wen], [1]).list, [user])
  // Detached: the element's row goes, the user's stays.
  assert.deepEqual(syncElementLoras(on.list, on.tracked, [], []).list, [user])
})

test('a LoRA the user already had stays theirs: no claim, not removed', () => {
  const user = { lora: 'wen.safetensors', weight: 1, enabled: false }
  const out = syncElementLoras([user], [], [{ element_asset_id: 1, lora_key: 'wen', path: 'wen.safetensors', weight: 0.8 }], [1])
  assert.deepEqual(out.list, [user])
  assert.equal(out.tracked[0].prior, true)
  assert.equal(elementOwnedLoraPaths(out.tracked).size, 0)
  assert.deepEqual(syncElementLoras(out.list, out.tracked, [], []).list, [user])
})

test('captions drop the parts every title shares, structurally', () => {
  assert.deepEqual(
    shortCaptions(['Skipper, front, laughing, yellow jacket', 'Skipper, profile, neutral, yellow jacket', 'Skipper, back, angry, yellow jacket']),
    ['front, laughing', 'profile, neutral', 'back, angry'],
  )
  // Nothing shared: as written.
  assert.deepEqual(shortCaptions(['Front, laughing, outfit 2', 'Profile, neutral, outfit 1']), ['Front, laughing, outfit 2', 'Profile, neutral, outfit 1'])
  // Same shape: a shared part in the middle goes too (a filter for "laugh" leaves these).
  assert.deepEqual(
    shortCaptions(['Front, laughing, outfit 2', '3/4, laughing, outfit 2', 'Front, laughing, outfit 3']),
    ['Front, outfit 2', '3/4, outfit 2', 'Front, outfit 3'],
  )
  // Every title keeps at least one part; untitled stays empty; one title stays whole.
  assert.deepEqual(shortCaptions(['Mug, front', 'Mug, front, label detail', '']), ['front', 'front, label detail', ''])
  assert.deepEqual(shortCaptions(['Mug', 'Mug, front']), ['Mug', 'Mug, front'])
  assert.deepEqual(shortCaptions(['Wen, turnaround']), ['Wen, turnaround'])
})

test('guidance numbers images as Run sends them: the user’s first, then the elements’', () => {
  const selected = [ref(2), ref(3)]
  // The user's one image, then the elements' in the order they go out.
  assert.equal(
    renderGuidance('Keep her face from {ref:1}; the stall is {ref:2}. Ignore {ref:5}.', selected, 1, [ref(2), ref(3)]),
    'Keep her face from image 2; the stall is image 3. Ignore a reference image.',
  )
  assert.equal(renderGuidance('{ref:2} sets the mood. {ref:9} is gone.', selected, 1, [ref(2), ref(3)]), 'Image 3 sets the mood. A reference image is gone.')
  // The user added the same picture the element checks: the guidance still points at the element's copy.
  assert.equal(renderGuidance('{ref:1} is her face.', [ref(2)], 2, [ref(2)]), 'Image 3 is her face.')
  // An image that doesn't go out isn't numbered.
  assert.equal(renderGuidance('{ref:1} is her face.', [ref(2)], 1, []), 'A reference image is her face.')
})

test('a preset keeps the elements’ own LoRA rows as they are', () => {
  const tracked = [
    { element_asset_id: 1, lora_key: 'w', path: 'wen.safetensors', weight: 0.8 },
    { element_asset_id: 1, lora_key: 'm', path: 'mine.safetensors', weight: 1, prior: true },
  ]
  const current = [{ lora: 'mine.safetensors', weight: 1, enabled: true }, { lora: 'wen.safetensors', weight: 0.5, enabled: false }]
  const preset = [{ lora: 'style.safetensors', weight: 0.6, enabled: true }]
  assert.deepEqual(keepOwnedLoraRows(preset, current, tracked), [...preset, { lora: 'wen.safetensors', weight: 0.5, enabled: false }])
  assert.equal(keepOwnedLoraRows(preset, current, []), preset)
})

test('a LoRA the first version had off stays off and owns no row', () => {
  const tracked = [{ element_asset_id: 1, lora_key: 'wen', path: '', weight: 0, off: true }]
  assert.equal(observeLoraEdits([], tracked), null)
  assert.equal(elementOwnedLoraPaths(tracked).size, 0)
  // Not wanted by a plan (it's excluded) and remembered.
  assert.deepEqual(syncElementLoras([], tracked, [], [1]).tracked, tracked)
})

test('Remix gives an element its images and LoRAs back; the user’s stay theirs', () => {
  const inputs = [{ media_id: 9 }, { media_id: 4 }, { media_id: 2 }, { media_id: 3 }]
  const lineage = [{ asset_id: 1, name: 'Wen', refs: [{ member_key: 'a', media_id: 2 }, { member_key: 'b', media_id: 3 }], loras: ['wen.safetensors'] }]
  const loras = [{ lora: 'style.safetensors', weight: 1 }, { lora: 'wen.safetensors', weight: 0.8 }]
  const out = withoutElementInputs(inputs, loras, lineage)
  assert.deepEqual(out.sourceInputs.map(i => i.media_id), [9, 4])
  assert.deepEqual(out.loras.map(l => l.lora), ['style.safetensors'])
  // The same library image as the user's own first image: only the element's copy (at the end) goes.
  assert.deepEqual(withoutElementInputs([{ media_id: 2 }, { media_id: 2 }], [], lineage).sourceInputs.map(i => i.media_id), [2])
  assert.deepEqual(withoutElementInputs(inputs, loras, null), { sourceInputs: inputs, loras })
})

test('a preset keeps no elements and none of the LoRA rows they added', () => {
  const state = {
    prompt: 'p',
    loras: [{ lora: 'style.safetensors' }, { lora: 'wen.safetensors' }, { lora: 'mine.safetensors' }],
    elements: { attached: [{ asset_id: 1 }], images: [], loras: [
      { element_asset_id: 1, lora_key: 'w', path: 'wen.safetensors', weight: 1 },
      { element_asset_id: 1, lora_key: 'm', path: 'mine.safetensors', weight: 1, prior: true },
    ] },
  }
  const out = withoutElements(state)
  assert.equal('elements' in out, false)
  assert.deepEqual(out.loras.map((l: any) => l.lora), ['style.safetensors', 'mine.safetensors'])
})

test('another shot arriving: staying elements keep their rows, leaving ones go unless the shot brings them as the user’s', () => {
  const tracked = [
    { element_asset_id: 1, lora_key: 'w', path: 'wen.safetensors', weight: 0.7, off: true },
    { element_asset_id: 2, lora_key: 's', path: 'sk.safetensors', weight: 0.8 },
    { element_asset_id: 3, lora_key: 'm', path: 'mug.safetensors', weight: 0.8 },
  ]
  // The incoming list switched everything off; it brings mug as the user's own.
  const incoming = [
    { lora: 'wen.safetensors', weight: 0.7, enabled: false },
    { lora: 'sk.safetensors', weight: 0.8, enabled: false },
    { lora: 'mug.safetensors', weight: 1, enabled: true },
  ]
  const out = restoredLoraRows(incoming, tracked, [1], ['mug.safetensors'])
  assert.deepEqual(out.list, [{ lora: 'wen.safetensors', weight: 0.7, enabled: false }, { lora: 'mug.safetensors', weight: 1, enabled: true }])
  assert.deepEqual(out.keep, [tracked[0]])
})

test('each handoff owns its hold: only the last one out lets the elements pick', () => {
  const holds = handoffHolds()
  const startup = holds.take()
  const remix = holds.take()
  // The hop path finds nothing to land and lets go of its own hold and the startup one: the Remix still holds.
  const hop = holds.take()
  assert.equal(holds.release(hop), false)
  assert.equal(holds.release(startup), false)
  assert.equal(holds.held(), true)
  // A superseded Remix lets go of its own only; the newer one still holds.
  const newer = holds.take()
  assert.equal(holds.release(remix), false)
  assert.equal(holds.release(remix), false)
  assert.equal(holds.held(), true)
  assert.equal(holds.release(newer), true)
  assert.equal(holds.held(), false)
  // A handoff that starts after the last release holds again; the queued pick must look and skip.
  const later = holds.take()
  assert.equal(holds.held(), true)
  // A newer Remix lets go of the one it replaces at once, without waiting for its request.
  const replacing = holds.take()
  assert.equal(holds.release(later), false)
  assert.equal(holds.release(replacing), true)
})
