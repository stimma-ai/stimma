import assert from 'node:assert/strict'
import test from 'node:test'
import { DEFAULT_VARIETY } from './fluentSubmit.ts'
import {
  cleanState, clearMode, modeOf, optionsOf, poolWithout, dropVariant, setMode, resetState,
} from './programChoices.ts'
import type { ChoicePool, ChoiceState, ProgramChoice, ProgramChoices, ProgramSlot, SlotMode } from './programWire.ts'
import {
  runRemoveSlotVariant,
  runSetChoice,
  runSetPrompting,
  runSetSlot,
  serializePromptChoices,
  serializePromptOptions,
  type PromptProgramAgentAdapter,
} from './promptAgentFluent.ts'

const personPool: ChoicePool = {
  kind: 'variants',
  state: 'ready',
  options: [
    '32-year-old woman of Korean descent with a sharp bob',
    '28-year-old man of Swedish descent with wavy hair',
    '36-year-old woman of Japanese descent in a linen shirt',
    '45-year-old non-binary person of Danish descent',
  ],
  variants: [
    { text: '32-year-old woman of Korean descent with a sharp bob', seeds: { descent: 'Korean', gender: 'woman', age: '32-year-old' } },
    { text: '28-year-old man of Swedish descent with wavy hair', seeds: { descent: 'Swedish', gender: 'man', age: '28-year-old' } },
    { text: '36-year-old woman of Japanese descent in a linen shirt', seeds: { descent: 'Japanese', gender: 'woman', age: '36-year-old' } },
    { text: '45-year-old non-binary person of Danish descent', seeds: { descent: 'Danish', gender: 'non-binary person', age: '45-year-old' } },
  ],
  person: {
    descent: {
      list: 'person.ethnicity',
      label: 'Descent',
      browse: 'region',
      parts: [
        { id: 'East Asia', values: ['Korean', 'Japanese', 'Chinese'] },
        { id: 'Northern Europe', values: ['Swedish', 'Danish'] },
      ],
    },
    gender: {
      list: 'person.gender',
      label: 'Gender',
      options: ['woman', 'man', 'trans woman', 'trans man', 'non-binary person'],
      fits: ['woman', 'man', 'non-binary person'],
    },
    age: {
      list: 'person.age_band',
      label: 'Age',
      options: ['18-24', '25-39', '40-64', '65-79', '80+'],
      stages: [
        { id: '18-24', label: '18–24', span: [18, 24], years: Array.from({ length: 7 }, (_, i) => 18 + i) },
        { id: '25-39', label: '25–39', span: [25, 39], years: Array.from({ length: 15 }, (_, i) => 25 + i) },
        { id: '40-64', label: '40–64', span: [40, 64], years: Array.from({ length: 25 }, (_, i) => 40 + i) },
        { id: '65-79', label: '65–79', span: [65, 79], years: Array.from({ length: 15 }, (_, i) => 65 + i) },
        { id: '80+', label: '80+', span: [80, 95], years: Array.from({ length: 16 }, (_, i) => 80 + i) },
      ],
    },
  },
}

const outfitOptions = Array.from({ length: 15 }, (_, i) =>
  i === 0 ? 'garish neon suit with silver lapels' : i === 1 ? 'charcoal linen blazer' : `outfit option ${i + 1}`,
)

const outfitPool: ChoicePool = {
  kind: 'variants',
  state: 'ready',
  options: [...outfitOptions],
  variants: outfitOptions.map(text => ({ text })),
  removed_count: 2,
}

function makeFakeProgram(overrides: {
  status?: string
  slots?: ProgramSlot[]
  choices?: ProgramChoice[]
  states?: ProgramChoices
  pools?: Record<string, ChoicePool>
  failRemove?: boolean
} = {}) {
  const slots: ProgramSlot[] = overrides.slots ?? [
    { id: 'person', n: 1, kind: 'person', label: 'Person', words: 'person', state: 'ready' },
    { id: 'outfit', n: 2, kind: 'free', label: 'Outfit', words: 'outfit', state: 'ready' },
    { id: 'tower', n: 3, kind: 'free', label: 'Eiffel Tower', words: 'Eiffel Tower', state: 'ready', one: true },
  ]
  const choices: ProgramChoice[] = overrides.choices ?? [
    { id: 'person', slot: 'person', kind: 'variants', label: 'Person' },
    { id: 'outfit', slot: 'outfit', kind: 'variants', label: 'Outfit' },
    { id: 'tower', slot: 'tower', kind: 'variants', label: 'Eiffel Tower' },
    { id: 'list1', kind: 'pick', source: 'list', label: 'dusk / dawn', options: ['dusk', 'dawn'] },
  ]
  const slotById: Record<string, ProgramSlot> = Object.fromEntries(slots.map(s => [s.id, s]))
  const states: ProgramChoices = structuredClone(overrides.states ?? {})
  const pools: Record<string, ChoicePool> = structuredClone(overrides.pools ?? {
    person: personPool,
    outfit: outfitPool,
    tower: { kind: 'variants', state: 'ready', options: ['Eiffel Tower in morning mist'], variants: [{ text: 'Eiffel Tower in morning mist' }] },
  })
  const removedCalls: Array<{ id: string; text: string }> = []
  let setStateCalls = 0
  let clearModeCalls = 0
  let setModeCalls = 0

  const adapter: PromptProgramAgentAdapter = {
    status: { value: overrides.status ?? 'ready' },
    choices: { value: choices },
    slotById: { value: slotById },
    states: { value: states },
    poolOf: (c) => pools[typeof c === 'string' ? c : c.id] || null,
    optionsOf: (c) => optionsOf(c, pools[c.id] || null, states[c.id]),
    modeOf: (id) => modeOf(slotById[id], states[id]),
    setMode: (id, mode: SlotMode) => {
      setModeCalls++
      const next = setMode(states[id], mode)
      if (next) states[id] = next
      else delete states[id]
    },
    clearMode: (id) => {
      clearModeCalls++
      const next = clearMode(states[id])
      if (next) states[id] = next
      else delete states[id]
    },
    setState: (id, s: ChoiceState | null) => {
      setStateCalls++
      const keptMode = states[id]?.mode
      const clean = cleanState(keptMode && !s?.mode ? { ...(s || {}), mode: keptMode } : s)
      if (clean) states[id] = clean
      else delete states[id]
    },
    setValues: (id, values: string[]) => {
      const s = states[id]
      const base = resetState(s)
      adapter.setState(id, values.length ? { ...(base || {}), values } : base)
    },
    removeVariant: async (id, text) => {
      if (overrides.failRemove) throw new Error('network down')
      removedCalls.push({ id, text })
      if (pools[id]) {
        pools[id] = { ...poolWithout(pools[id], text), removed_count: (pools[id].removed_count || 0) + 1 }
      }
      adapter.setState(id, dropVariant(states[id], text))
    },
  }

  return {
    adapter,
    states,
    pools,
    removedCalls,
    counts: () => ({ setStateCalls, clearModeCalls, setModeCalls }),
  }
}

// --- serializePromptOptions -------------------------------------------------

test('serializePromptOptions exposes mode, detail, and variety dial defaults/clamping', () => {
  const varyDefault = serializePromptOptions({
    rawMode: false, directMode: false, promptBrand: 'Fluent', llmUnconfigured: false, detailName: 'medium',
  })
  assert.deepEqual(varyDefault, {
    mode: 'vary',
    mode_names: { vary: 'Fluent', direct: 'Direct', raw: 'Raw' },
    detail: 'medium',
    variety: DEFAULT_VARIETY,
  })

  const varyWithStored = serializePromptOptions({
    rawMode: false, directMode: false, promptBrand: 'Fluent', llmUnconfigured: true, detailName: 'high', variety: 1.4,
  })
  assert.equal(varyWithStored.variety, 1)
  assert.match(varyWithStored.note || '', /No chat model/)

  const directPlain = serializePromptOptions({
    rawMode: false, directMode: true, promptBrand: 'Fluent', llmUnconfigured: false, detailName: 'off',
  })
  assert.equal(directPlain.mode, 'direct')
  assert.equal('variety' in directPlain, false)

  const rawWithStoredVariety = serializePromptOptions({
    rawMode: true, directMode: false, promptBrand: 'Fluent', llmUnconfigured: true, detailName: 'off', variety: 0.25,
  })
  assert.equal(rawWithStoredVariety.mode, 'raw')
  assert.equal(rawWithStoredVariety.variety, 0.25)
  assert.equal('note' in rawWithStoredVariety, false)
})

// --- serializePromptChoices -------------------------------------------------

test('serializePromptChoices exposes rich slot and list metadata', () => {
  const { adapter } = makeFakeProgram({
    states: {
      person: {
        seeds: {
          gender: { values: ['woman'] },
          age: { years: [30, 31, 32, 33, 34, 35, 36, 37, 38, 39] },
          descent: { groups: { region: ['East Asia'] } },
        },
      },
      outfit: { values: ['charcoal linen blazer'] },
      list1: { values: ['dusk'] },
    },
  })

  const serialized = serializePromptChoices(adapter)!
  assert.equal(serialized.length, 4)

  const person = serialized.find(c => c.id === 'person')!
  assert.equal(person.type, 'slot')
  assert.equal(person.words, 'person')
  assert.equal(person.kind, 'person')
  assert.equal(person.mode, 'kind')
  assert.deepEqual(person.seeds, {
    gender: ['woman'],
    age: '30–39',
    descent: ['East Asia'],
  })
  assert.deepEqual(person.available_filters, {
    gender: ['woman', 'man', 'non-binary person'],
    age: '18-80+',
    descent_regions: ['East Asia', 'Northern Europe'],
  })
  // Filtered preview only shows the 2 matching variants while total_options reports full pool count.
  assert.equal(person.options.length, 2)
  assert.equal(person.total_options, 4)

  const outfit = serialized.find(c => c.id === 'outfit')!
  assert.equal(outfit.type, 'slot')
  assert.equal(outfit.options.length, 12)
  assert.equal(outfit.total_options, 15)
  assert.deepEqual(outfit.limited_to, ['charcoal linen blazer'])
  assert.equal(outfit.removed_count, 2)

  const tower = serialized.find(c => c.id === 'tower')!
  assert.equal(tower.mode, 'one')

  const list = serialized.find(c => c.id === 'list1')!
  assert.equal(list.type, 'list')
  assert.equal('words' in list, false)
  assert.equal('kind' in list, false)
  assert.equal('mode' in list, false)
  assert.deepEqual(list.options, ['dusk', 'dawn'])
  assert.equal(list.total_options, 2)
  assert.deepEqual(list.limited_to, ['dusk'])
})

test('serializePromptChoices reports as_written mode when slot failed to prepare', () => {
  const { adapter } = makeFakeProgram({
    slots: [{ id: 'fog', n: 1, kind: 'free', label: 'Fog', words: 'thick fog', state: 'as_written' }],
    choices: [{ id: 'fog', slot: 'fog', kind: 'variants', label: 'Fog' }],
    pools: { fog: { kind: 'variants', state: 'as_written', options: [] } },
  })
  const serialized = serializePromptChoices(adapter)!
  assert.equal(serialized[0].mode, 'as_written')
  assert.equal(serialized[0].total_options, 0)
})

test('serializePromptChoices returns undefined when program is not ready', () => {
  const { adapter } = makeFakeProgram({ status: 'stale' })
  assert.equal(serializePromptChoices(adapter), undefined)
})

// --- runSetPrompting --------------------------------------------------------

test('runSetPrompting updates mode, detail, and clamped variety cleanly', () => {
  const applied: Record<string, unknown> = {}
  const host = {
    promptBrand: 'Fluent',
    detailNames: { off: 'off', fill: 'medium', expand: 'high' },
    setMode: (w: string) => { applied.mode = w },
    setDetail: (d: string) => { applied.detail = d },
    setVariety: (v: number) => { applied.variety = v },
  }

  assert.equal(runSetPrompting({ mode: 'vary', detail: 'high', variety: 0.85 }, host), 'Fluent, detail high, variety 0.85')
  assert.deepEqual(applied, { mode: 'fluent', detail: 'expand', variety: 0.85 })

  assert.equal(runSetPrompting({ variety: 2.5 }, host), 'variety 1')
  assert.equal(applied.variety, 1)
  assert.equal(runSetPrompting({ variety: -0.4 }, host), 'variety 0')
  assert.equal(applied.variety, 0)

  assert.match(runSetPrompting({ variety: 'wild' }, host), /Invalid variety/)
  assert.match(runSetPrompting({ variety: true }, host), /Invalid variety/)
  assert.match(runSetPrompting({ mode: 'bogus' }, host), /Unknown mode/)
  assert.match(runSetPrompting({ detail: 'ultra' }, host), /Unknown detail/)
  assert.match(runSetPrompting({}, host), /Pass mode, detail, variety/)
})

// --- runSetChoice -----------------------------------------------------------

test('runSetChoice pins lists and slots and preserves active person filters on slots', () => {
  const { adapter, states } = makeFakeProgram({
    states: {
      person: {
        seeds: { gender: { values: ['woman'] } },
      },
    },
  })

  // List exact match and unpin
  assert.equal(runSetChoice({ choice: 'list1', values: ['dusk'] }, adapter), 'pinned dusk / dawn')
  assert.deepEqual(states.list1.values, ['dusk'])
  assert.equal(runSetChoice({ choice: 'list1', values: [] }, adapter), 'dusk / dawn varies freely')
  assert.equal(states.list1, undefined)

  // List missing option tells agent to edit {a|b} list
  const listErr = runSetChoice({ choice: 'list1', values: ['noon'] }, adapter)
  assert.match(listErr, /edit the \{a\|b\} list/)

  // Pinning and unpinning a person slot keeps active seeds intact (matching the picker)
  assert.equal(runSetChoice({ choice: 'person', values: ['Korean descent'] }, adapter), 'pinned Person')
  assert.deepEqual(states.person.values, ['32-year-old woman of Korean descent with a sharp bob'])
  assert.deepEqual(states.person.seeds, { gender: { values: ['woman'] } })
  assert.equal(runSetChoice({ choice: 'person', values: [] }, adapter), 'Person unpinned (filters kept)')
  assert.equal(states.person.values, undefined)
  assert.deepEqual(states.person.seeds, { gender: { values: ['woman'] } })

  // Slot unambiguous substring match
  assert.equal(runSetChoice({ choice: 'Outfit', values: ['linen blazer'] }, adapter), 'pinned Outfit')
  assert.deepEqual(states.outfit.values, ['charcoal linen blazer'])

  // Slot ambiguous substring fails cleanly without mutating
  const ambig = runSetChoice({ choice: 'outfit', values: ['outfit option'] }, adapter)
  assert.match(ambig, /matches multiple Outfit options/)
  assert.deepEqual(states.outfit.values, ['charcoal linen blazer'])

  // Slot missing option points to <words> / set_slot (not list)
  const slotErr = runSetChoice({ choice: 'outfit', values: ['spacesuit'] }, adapter)
  assert.match(slotErr, /set_slot/)
  assert.doesNotMatch(slotErr, /prompt's list/)
})

// --- runSetSlot -------------------------------------------------------------

test('runSetSlot configures person filters atomically without dropping compatible pins', async () => {
  const { adapter, states, counts } = makeFakeProgram({
    states: {
      person: {
        values: ['28-year-old man of Swedish descent with wavy hair'],
      },
    },
  })

  // Multi-value gender filter ["woman", "man"] must keep a pinned man (no intermediate pruning!)
  const keepMan = await runSetSlot({ slot: 'person', gender: ['woman', 'man'] }, adapter)
  assert.equal(keepMan, 'updated Person (gender: woman, man)')
  assert.deepEqual(states.person.values, ['28-year-old man of Swedish descent with wavy hair'])
  assert.deepEqual(states.person.seeds?.gender, { values: ['woman', 'man'] })

  // Multi-value descent filter ["East Asia", "Swedish"] keeps a pinned Swedish variant
  const keepSwedish = await runSetSlot({ slot: 'person', descent: ['East Asia', 'Swedish'] }, adapter)
  assert.equal(keepSwedish, 'updated Person (descent: East Asia, Swedish)')
  assert.deepEqual(states.person.values, ['28-year-old man of Swedish descent with wavy hair'])

  // Set gender (plural synonym), age (decade shorthand), and descent in one call; prunes incompatible pin
  const res = await runSetSlot({
    slot: 'Person',
    gender: ['women'],
    age: '30s',
    descent: ['East Asia', 'Danish'],
  }, adapter)
  assert.equal(res, 'updated Person (gender: woman; age: 30–39; descent: East Asia, Danish)')
  assert.equal(counts().setStateCalls, 3)
  assert.equal(states.person.values, undefined)
  assert.deepEqual(states.person.seeds?.gender, { values: ['woman'] })
  assert.deepEqual(states.person.seeds?.age, { years: [30, 31, 32, 33, 34, 35, 36, 37, 38, 39] })
  assert.deepEqual(states.person.seeds?.descent, { values: ['Danish'], groups: { region: ['East Asia'] } })

  // Open upper bound age ("65+") and single year ("42")
  assert.equal(await runSetSlot({ slot: 'person', age: '65+' }, adapter), 'updated Person (age: 65+)')
  assert.equal(states.person.seeds?.age?.years?.[0], 65)
  assert.equal(states.person.seeds?.age?.years?.at(-1), 95)

  assert.equal(await runSetSlot({ slot: 'person', age: '42' }, adapter), 'updated Person (age: 42)')
  assert.deepEqual(states.person.seeds?.age, { years: [42] })

  // Clear all filters back to Any
  assert.equal(await runSetSlot({ slot: 'person', gender: [], age: 'any', descent: [] }, adapter),
    'updated Person (gender: Any; age: Any; descent: Any)')
  assert.equal(states.person, undefined)
})

test('runSetSlot matches picker Add Variety (setMode + rewrite) and two-step mode+filter flow', async () => {
  const { adapter, states, counts } = makeFakeProgram()

  // Switch 'one'-default slot to 'kind', then back to 'one' (uses clearMode)
  assert.equal(await runSetSlot({ slot: 'tower', mode: 'kind' }, adapter), 'updated Eiffel Tower (mode: kind)')
  assert.equal(states.tower.mode, 'kind')
  assert.equal(await runSetSlot({ slot: 'tower', mode: 'one' }, adapter), 'updated Eiffel Tower (mode: one)')
  assert.equal(states.tower, undefined)
  assert.equal(counts().clearModeCalls, 1)

  // Specific-word slot (<woman>, slot.one falsy): Add Variety rewrites to wider kind (<person>) via host
  const rewrites: Array<{ n: number; words: string; kind: string }> = []
  const womanProg = makeFakeProgram({
    slots: [{ id: 'woman', n: 1, kind: 'person', label: 'Woman', words: 'woman', state: 'ready' }],
    choices: [{ id: 'woman', slot: 'woman', kind: 'variants', label: 'Woman' }],
    pools: { woman: personPool },
  })
  const widened = await runSetSlot(
    { slot: 'woman', mode: 'kind' },
    womanProg.adapter,
    {
      slotKind: async () => 'person',
      varySlot: (s, kind) => { rewrites.push({ ...s, kind }) },
    },
  )
  assert.equal(widened, 'broadened Woman to <person> (mode: kind)')
  assert.deepEqual(rewrites, [{ n: 1, words: 'woman', kind: 'person' }])

  // Already-broad slot (<person>, no wider kind): mode='kind' does not falsely claim success
  const noWider = await runSetSlot(
    { slot: 'person', mode: 'kind' },
    adapter,
    { slotKind: async () => '' },
  )
  assert.match(noWider, /no wider variety mode/)

  // Person slot in 'one' mode + filters in one call: switches mode first and instructs retry
  const namedPerson = makeFakeProgram({
    slots: [{ id: 'marie', n: 1, kind: 'person', label: 'Marie', words: 'Marie Curie', state: 'ready', one: true }],
    choices: [{ id: 'marie', slot: 'marie', kind: 'variants', label: 'Marie' }],
    pools: { marie: { kind: 'variants', state: 'ready', options: ['Marie Curie in a lab'] } },
  })
  const twoStep = await runSetSlot({ slot: 'marie', mode: 'kind', gender: ['woman'] }, namedPerson.adapter)
  assert.equal(namedPerson.states.marie.mode, 'kind')
  assert.match(twoStep, /switched Marie to mode 'kind'.*call set_slot again/)

  // as_written gives clear guidance to remove angle brackets
  assert.match(await runSetSlot({ slot: 'outfit', mode: 'as_written' }, adapter), /remove the <\.\.\.> brackets/)

  // Rejects person filters on non-person slots and lists
  assert.match(await runSetSlot({ slot: 'outfit', gender: ['woman'] }, adapter), /not a person slot/)
  assert.match(await runSetSlot({ slot: 'list1', mode: 'kind' }, adapter), /\{a\|b\} list, not a slot/)

  // Rejects disallowed gender, out-of-range age, and unknown descent without mutating
  assert.match(await runSetSlot({ slot: 'person', gender: ['trans woman'] }, adapter), /isn't available for Person's gender filter/)
  assert.match(await runSetSlot({ slot: 'person', age: '10-15' }, adapter), /outside Person's allowed range \(18–80\+\)/)
  assert.match(await runSetSlot({ slot: 'person', descent: ['Martian'] }, adapter), /Available regions: East Asia, Northern Europe/)
  assert.equal(states.person, undefined)
})

// --- runRemoveSlotVariant & ambiguous shared labels -------------------------

test('runRemoveSlotVariant drops exact or unambiguous substring matches and rejects ambiguous ones', async () => {
  const { adapter, removedCalls, pools } = makeFakeProgram()

  // Substring match drops neon suit
  const ok = await runRemoveSlotVariant({ slot: 'outfit', variants: ['neon suit'] }, adapter)
  assert.equal(ok, 'removed 1 variant from Outfit')
  assert.deepEqual(removedCalls, [{ id: 'outfit', text: 'garish neon suit with silver lapels' }])
  assert.equal(pools.outfit.options.includes('garish neon suit with silver lapels'), false)

  // Ambiguous substring rejects without calling removeVariant
  const ambig = await runRemoveSlotVariant({ slot: 'outfit', variants: ['outfit option'] }, adapter)
  assert.match(ambig, /matches multiple Outfit variants/)
  assert.equal(removedCalls.length, 1)

  // Missing variant rejects cleanly
  const missing = await runRemoveSlotVariant({ slot: 'outfit', variants: ['tuxedo'] }, adapter)
  assert.match(missing, /didn't match any variant/)

  // List rejects cleanly
  const listErr = await runRemoveSlotVariant({ slot: 'list1', variants: ['dusk'] }, adapter)
  assert.match(listErr, /\{a\|b\} list, not a slot/)

  // Server failure returns readable message
  const failing = makeFakeProgram({ failRemove: true })
  const err = await runRemoveSlotVariant({ slot: 'outfit', variants: ['neon suit'] }, failing.adapter)
  assert.match(err, /Failed to remove variant from Outfit: network down/)
})

test('shared reader labels are rejected as ambiguous instead of silently picking the first slot', async () => {
  const dup = makeFakeProgram({
    slots: [
      { id: 'woman', n: 1, kind: 'person', label: 'Person 1', words: 'woman', state: 'ready' },
      { id: 'man', n: 2, kind: 'person', label: 'Person 2', words: 'man', state: 'ready' },
    ],
    choices: [
      { id: 'woman', slot: 'woman', kind: 'variants', label: 'person' },
      { id: 'man', slot: 'man', kind: 'variants', label: 'person' },
    ],
    pools: {
      woman: personPool,
      man: personPool,
    },
  })

  // Ambiguous raw label "person" must NOT silently pick 'woman' and delete from it
  const rem = await runRemoveSlotVariant({ slot: 'person', variants: ['Korean'] }, dup.adapter)
  assert.match(rem, /matches multiple slots \(woman, man\)/)
  assert.equal(dup.removedCalls.length, 0)

  const set = await runSetSlot({ slot: 'person', gender: ['woman'] }, dup.adapter)
  assert.match(set, /matches multiple slots \(woman, man\)/)

  const ch = runSetChoice({ choice: 'person', values: ['Korean'] }, dup.adapter)
  assert.match(ch, /matches multiple choices \(woman, man\)/)

  // Exact id and unique display label ("Person 2") still resolve cleanly
  const ok = await runRemoveSlotVariant({ slot: 'Person 2', variants: ['Korean'] }, dup.adapter)
  assert.equal(ok, 'removed 1 variant from Person 2')
  assert.deepEqual(dup.removedCalls, [{ id: 'man', text: '32-year-old woman of Korean descent with a sharp bob' }])
})
