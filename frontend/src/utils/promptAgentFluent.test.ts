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
    program: { value: { key: 'prog-1' } },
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
  assert.match(varyWithStored.note || '', /No AI is connected/)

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

test('runSetChoice rejects pinning variants hidden by active person filters (S9)', () => {
  const { adapter, states } = makeFakeProgram({
    states: {
      person: {
        seeds: { gender: { values: ['woman'] } },
      },
    },
  })

  // Man variant exists in the unfiltered pool, but is hidden by the active woman filter
  const hidden = runSetChoice({ choice: 'person', values: ['Swedish descent'] }, adapter)
  assert.match(hidden, /hidden by Person's active person filters/)
  assert.equal(states.person.values, undefined)
  assert.deepEqual(states.person.seeds, { gender: { values: ['woman'] } })

  // Matching woman variant still pins cleanly
  assert.equal(runSetChoice({ choice: 'person', values: ['Korean descent'] }, adapter), 'pinned Person')
  assert.deepEqual(states.person.values, ['32-year-old woman of Korean descent with a sharp bob'])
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

test('runSetSlot matches picker Add Variety (setMode + rewrite), reports combined outcomes, and refreshes slot IDs', async () => {
  const { adapter, states, counts } = makeFakeProgram()

  // Switch 'one'-default slot to 'kind', then back to 'one' (uses clearMode)
  assert.equal(await runSetSlot({ slot: 'tower', mode: 'kind' }, adapter), "switched Eiffel Tower to mode 'kind' (mode: kind)")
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
      varySlot: (s, kind) => { rewrites.push({ ...s, kind }); return true },
    },
  )
  assert.equal(widened, 'broadened Woman to <person> (mode: kind)')
  assert.deepEqual(rewrites, [{ n: 1, words: 'woman', kind: 'person' }])

  // Already-broad slot (<person>, no wider kind): mode='kind' alone fails; combined with filters reports both (S2)
  const noWider = await runSetSlot(
    { slot: 'person', mode: 'kind' },
    adapter,
    { slotKind: async () => '' },
  )
  assert.match(noWider, /no wider variety mode/)

  const bothOutcomes = await runSetSlot(
    { slot: 'person', mode: 'kind', gender: ['woman'] },
    adapter,
    { slotKind: async () => '' },
  )
  assert.equal(bothOutcomes, 'updated Person (no wider variety mode; gender: woman)')
  assert.deepEqual(states.person.seeds?.gender, { values: ['woman'] })
  await runSetSlot({ slot: 'person', gender: [] }, adapter)

  // S3: Broadening <woman> alongside an existing <person> refreshes to person_2 and applies filters to person_2
  const twoPeople = makeFakeProgram({
    slots: [
      { id: 'person', n: 1, kind: 'person', label: 'Person', words: 'person', state: 'ready' },
      { id: 'woman', n: 2, kind: 'person', label: 'Woman', words: 'woman', state: 'ready' },
    ],
    choices: [
      { id: 'person', slot: 'person', kind: 'variants', label: 'Person' },
      { id: 'woman', slot: 'woman', kind: 'variants', label: 'Woman' },
    ],
    pools: { person: personPool, woman: personPool },
  })
  const broadenedWithFilters = await runSetSlot(
    { slot: 'woman', mode: 'kind', gender: ['man'] },
    twoPeople.adapter,
    {
      slotKind: async () => 'person',
      varySlot: () => true,
      refreshSlot: async ({ n, words }) => {
        assert.equal(n, 2)
        assert.equal(words, 'person')
        twoPeople.adapter.choices.value = [
          { id: 'person', slot: 'person', kind: 'variants', label: 'Person' },
          { id: 'person_2', slot: 'person_2', kind: 'variants', label: 'Person' },
        ]
        twoPeople.adapter.slotById.value = {
          person: { id: 'person', n: 1, kind: 'person', label: 'Person 1', words: 'person', state: 'ready' },
          person_2: { id: 'person_2', n: 2, kind: 'person', label: 'Person 2', words: 'person', state: 'ready' },
        }
        twoPeople.pools.person_2 = personPool
        return 'person_2'
      },
    },
  )
  assert.equal(broadenedWithFilters, 'broadened Woman to <person> (slot id: person_2; gender: man)')
  assert.equal(twoPeople.states.person, undefined)
  assert.deepEqual(twoPeople.states.person_2.seeds?.gender, { values: ['man'] })

  // S3: Mode-only broadening also returns the new person_2 ID and available filters for same-turn follow-ups
  const twoPeopleModeOnly = makeFakeProgram({
    slots: [
      { id: 'person', n: 1, kind: 'person', label: 'Person', words: 'person', state: 'ready' },
      { id: 'woman', n: 2, kind: 'person', label: 'Woman', words: 'woman', state: 'ready' },
    ],
    choices: [
      { id: 'person', slot: 'person', kind: 'variants', label: 'Person' },
      { id: 'woman', slot: 'woman', kind: 'variants', label: 'Woman' },
    ],
    pools: { person: personPool, woman: personPool },
  })
  const broadenedModeOnly = await runSetSlot(
    { slot: 'woman', mode: 'kind' },
    twoPeopleModeOnly.adapter,
    {
      slotKind: async () => 'person',
      varySlot: () => true,
      refreshSlot: async () => {
        twoPeopleModeOnly.adapter.choices.value = [
          { id: 'person', slot: 'person', kind: 'variants', label: 'Person' },
          { id: 'person_2', slot: 'person_2', kind: 'variants', label: 'Person' },
        ]
        twoPeopleModeOnly.adapter.slotById.value = {
          person: { id: 'person', n: 1, kind: 'person', label: 'Person 1', words: 'person', state: 'ready' },
          person_2: { id: 'person_2', n: 2, kind: 'person', label: 'Person 2', words: 'person', state: 'ready' },
        }
        twoPeopleModeOnly.pools.person_2 = personPool
        return 'person_2'
      },
    },
  )
  assert.match(broadenedModeOnly, /slot id: person_2/)
  assert.match(broadenedModeOnly, /available filters \(gender: woman, man/)

  // S3: Person slot in 'one' mode + filters in one call applies filters after refreshSlot loads pool.person
  const namedPerson = makeFakeProgram({
    slots: [{ id: 'marie', n: 1, kind: 'person', label: 'Marie', words: 'Marie Curie', state: 'ready', one: true }],
    choices: [{ id: 'marie', slot: 'marie', kind: 'variants', label: 'Marie' }],
    pools: { marie: { kind: 'variants', state: 'ready', options: ['Marie Curie in a lab'] } },
  })
  const oneToKind = await runSetSlot(
    { slot: 'marie', mode: 'kind', gender: ['woman'] },
    namedPerson.adapter,
    {
      refreshSlot: async ({ id }) => {
        namedPerson.adapter.slotById.value.marie = { ...namedPerson.adapter.slotById.value.marie, one: false }
        namedPerson.pools.marie = personPool
        return id
      },
    },
  )
  assert.equal(oneToKind, "switched Marie to mode 'kind' (gender: woman)")
  assert.equal(namedPerson.states.marie.mode, 'kind')
  assert.deepEqual(namedPerson.states.marie.seeds?.gender, { values: ['woman'] })

  // Switching back to mode='one' + filters when currently in mode='kind' rejects before mutating
  const badClearWithFilter = await runSetSlot({ slot: 'marie', mode: 'one', gender: ['man'] }, namedPerson.adapter)
  assert.match(badClearWithFilter, /in 'one' \(Add Detail\) mode has no person filters/)
  assert.equal(namedPerson.states.marie.mode, 'kind')

  // S3 fallback: when filters are still loading after refreshSlot, reply includes the refreshed target ID
  const slowReload = makeFakeProgram({
    slots: [{ id: 'marie', n: 1, kind: 'person', label: 'Marie', words: 'Marie Curie', state: 'ready', one: true }],
    choices: [{ id: 'marie', slot: 'marie', kind: 'variants', label: 'Marie' }],
    pools: { marie: { kind: 'variants', state: 'ready', options: ['Marie Curie in a lab'] } },
  })
  const stillLoading = await runSetSlot(
    { slot: 'marie', mode: 'kind', gender: ['woman'] },
    slowReload.adapter,
    { refreshSlot: async ({ id }) => id },
  )
  assert.match(stillLoading, /slot="marie"/)

  // S10: If slot changes during async slotKind lookup, revalidate and abort before varySlot
  const staleProg = makeFakeProgram({
    slots: [{ id: 'woman', n: 1, kind: 'person', label: 'Woman', words: 'woman', state: 'ready' }],
    choices: [{ id: 'woman', slot: 'woman', kind: 'variants', label: 'Woman' }],
    pools: { woman: personPool },
  })
  let varyCalled = false
  const staleRes = await runSetSlot(
    { slot: 'woman', mode: 'kind' },
    staleProg.adapter,
    {
      slotKind: async () => {
        staleProg.adapter.slotById.value.woman = {
          id: 'woman', n: 1, kind: 'person', label: 'Woman', words: 'older woman', state: 'ready',
        }
        return 'person'
      },
      varySlot: () => { varyCalled = true; return true },
    },
  )
  assert.match(staleRes, /changed while looking up/)
  assert.equal(varyCalled, false)

  // S10: If varySlot cannot find the slot in the editor, report failure instead of success
  const missingEdit = await runSetSlot(
    { slot: 'woman', mode: 'kind' },
    womanProg.adapter,
    {
      slotKind: async () => 'person',
      varySlot: () => false,
    },
  )
  assert.match(missingEdit, /Could not broaden "Woman"/)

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

test('shared reader labels are rejected as ambiguous across both display and raw labels (S6)', async () => {
  // Raw labels "Person", "Person", and "person" -> display labels "Person 1", "Person 2", and "person".
  // Looking up "person" must flag ambiguity across all three instead of deleting from the third slot.
  const dup = makeFakeProgram({
    slots: [
      { id: 'woman', n: 1, kind: 'person', label: 'Person 1', words: 'woman', state: 'ready' },
      { id: 'man', n: 2, kind: 'person', label: 'Person 2', words: 'man', state: 'ready' },
      { id: 'guest', n: 3, kind: 'person', label: 'person', words: 'guest', state: 'ready' },
    ],
    choices: [
      { id: 'woman', slot: 'woman', kind: 'variants', label: 'Person' },
      { id: 'man', slot: 'man', kind: 'variants', label: 'Person' },
      { id: 'guest', slot: 'guest', kind: 'variants', label: 'person' },
    ],
    pools: {
      woman: personPool,
      man: personPool,
      guest: personPool,
    },
  })

  // Ambiguous label "person" must NOT silently pick 'guest' (unique display match) or 'woman'
  const rem = await runRemoveSlotVariant({ slot: 'person', variants: ['Korean'] }, dup.adapter)
  assert.match(rem, /matches multiple slots \(woman, man, guest\)/)
  assert.equal(dup.removedCalls.length, 0)

  const set = await runSetSlot({ slot: 'person', gender: ['woman'] }, dup.adapter)
  assert.match(set, /matches multiple slots \(woman, man, guest\)/)

  const ch = runSetChoice({ choice: 'person', values: ['Korean'] }, dup.adapter)
  assert.match(ch, /matches multiple choices \(woman, man, guest\)/)

  // Exact id and unique display label ("Person 2") still resolve cleanly
  const ok = await runRemoveSlotVariant({ slot: 'Person 2', variants: ['Korean'] }, dup.adapter)
  assert.equal(ok, 'removed 1 variant from Person 2')
  assert.deepEqual(dup.removedCalls, [{ id: 'man', text: '32-year-old woman of Korean descent with a sharp bob' }])

  const byId = await runRemoveSlotVariant({ slot: 'guest', variants: ['Swedish'] }, dup.adapter)
  assert.equal(byId, 'removed 1 variant from person')
  assert.equal(dup.removedCalls.length, 2)
})

test('runSetChoice rejects an exact hidden option instead of substring-matching a visible one (S9)', () => {
  const alexPool: ChoicePool = {
    ...personPool,
    variants: [
      { text: 'Alex', seeds: { gender: 'man', age: '30-year-old', descent: 'Swedish' } },
      { text: 'Alexandra', seeds: { gender: 'woman', age: '30-year-old', descent: 'Swedish' } },
    ],
    options: ['Alex', 'Alexandra'],
  }
  const { adapter, states } = makeFakeProgram({
    pools: { person: alexPool },
    states: { person: { seeds: { gender: { values: ['woman'] } } } },
  })

  // Exact hidden "Alex" must NOT fall through to substring-match visible "Alexandra"
  const res = runSetChoice({ choice: 'person', values: ['Alex'] }, adapter)
  assert.match(res, /"Alex" is hidden by Person's active person filters/)
  assert.equal(states.person.values, undefined)

  // Substring of visible option that doesn't exactly match a hidden one still works
  assert.equal(runSetChoice({ choice: 'person', values: ['andra'] }, adapter), 'pinned Person')
  assert.deepEqual(states.person.values, ['Alexandra'])
})

test('runSetSlot ignores mismatched ordinal on refresh (S3-P1), handles reading timeout (S3-P2), and waits on provisional person_pending pickers (S12)', async () => {
  // S3-P1: If rewrite is undone and refreshSlot returns the first <person> (n=1), never write filters to it
  const undone = makeFakeProgram({
    slots: [
      { id: 'person', n: 1, kind: 'person', label: 'Person', words: 'person', state: 'ready' },
      { id: 'woman', n: 2, kind: 'person', label: 'Woman', words: 'woman', state: 'ready' },
    ],
    choices: [
      { id: 'person', slot: 'person', kind: 'variants', label: 'Person' },
      { id: 'woman', slot: 'woman', kind: 'variants', label: 'Woman' },
    ],
    pools: { person: personPool, woman: personPool },
  })
  const undoneRes = await runSetSlot(
    { slot: 'woman', mode: 'kind', gender: ['man'] },
    undone.adapter,
    {
      slotKind: async () => 'person',
      varySlot: () => true,
      refreshSlot: async () => 'person', // wrong ordinal (n=1 instead of n=2)
    },
  )
  assert.match(undoneRes, /reloaded slot isn't ready yet/)
  assert.equal(undone.states.person, undefined)

  // S3-P2: Timeout while person_2 is still state='reading' (placeholder kind='free') must instruct retry with person_2
  const readingTimeout = makeFakeProgram({
    slots: [
      { id: 'person', n: 1, kind: 'person', label: 'Person', words: 'person', state: 'ready' },
      { id: 'woman', n: 2, kind: 'person', label: 'Woman', words: 'woman', state: 'ready' },
    ],
    choices: [
      { id: 'person', slot: 'person', kind: 'variants', label: 'Person' },
      { id: 'woman', slot: 'woman', kind: 'variants', label: 'Woman' },
    ],
    pools: { person: personPool, woman: personPool },
  })
  const readingRes = await runSetSlot(
    { slot: 'woman', mode: 'kind', gender: ['man'] },
    readingTimeout.adapter,
    {
      slotKind: async () => 'person',
      varySlot: () => true,
      refreshSlot: async () => {
        readingTimeout.adapter.choices.value = [
          { id: 'person', slot: 'person', kind: 'variants', label: 'Person' },
          { id: 'person_2', slot: 'person_2', kind: 'variants', label: 'person' },
        ]
        readingTimeout.adapter.slotById.value = {
          person: { id: 'person', n: 1, kind: 'person', label: 'Person', words: 'person', state: 'ready' },
          person_2: { id: 'person_2', n: 2, kind: 'free', label: 'person', words: 'person', state: 'reading' },
        }
        return 'person_2'
      },
    },
  )
  assert.match(readingRes, /still being read.*slot="person_2"/)
  assert.doesNotMatch(readingRes, /free slot/)

  // S12: Provisional person picker (person_pending: true) is omitted from serialization and rejected for filter writes
  const pendingProg = makeFakeProgram({
    pools: { person: { ...personPool, person_pending: true } },
  })
  const serialized = serializePromptChoices(pendingProg.adapter)!
  assert.equal(serialized.find(c => c.id === 'person')?.available_filters, undefined)
  const pendingFilter = await runSetSlot({ slot: 'person', age: '30s' }, pendingProg.adapter)
  assert.match(pendingFilter, /doesn't have person filters loaded yet/)
  assert.equal(pendingProg.states.person, undefined)
})

test('runRemoveSlotVariant stops mid-loop if the program key or target slot changes during an await (S13)', async () => {
  const { adapter, removedCalls } = makeFakeProgram()
  const origRemove = adapter.removeVariant
  adapter.removeVariant = async (id, text) => {
    await origRemove(id, text)
    // Simulate a prompt edit reassigning slots after the first deletion finishes
    adapter.program!.value = { key: 'prog-2' }
  }

  const res = await runRemoveSlotVariant(
    { slot: 'outfit', variants: ['neon suit', 'linen blazer'] },
    adapter,
  )
  assert.match(res, /removed 1 of 2 variants from Outfit, then stopped because the slot changed/)
  assert.equal(removedCalls.length, 1)
  assert.equal(removedCalls[0].text, 'garish neon suit with silver lapels')
})

test('runSetSlot handles an unread slot with stored one mode combining mode=kind and person filters (S3)', async () => {
  const unreadOne = makeFakeProgram({
    slots: [{ id: 'marie', n: 1, kind: 'free', label: 'Marie', words: 'Marie Curie', state: 'reading' }],
    choices: [{ id: 'marie', slot: 'marie', kind: 'variants', label: 'Marie' }],
    states: { marie: { mode: 'one' } },
    pools: {},
  })
  const res = await runSetSlot(
    { slot: 'marie', mode: 'kind', gender: ['woman'] },
    unreadOne.adapter,
    { refreshSlot: async ({ id }) => id },
  )
  assert.equal(unreadOne.states.marie.mode, 'kind')
  assert.match(res, /still being read.*slot="marie"/)
  assert.doesNotMatch(res, /free slot/)
})

test('runSetSlot omits unverified retry slot ID when mode=kind refresh is canceled (S3)', async () => {
  const canceled = makeFakeProgram({
    slots: [{ id: 'marie', n: 1, kind: 'person', label: 'Marie', words: 'Marie Curie', state: 'ready', one: true }],
    choices: [{ id: 'marie', slot: 'marie', kind: 'variants', label: 'Marie' }],
    pools: { marie: { kind: 'variants', state: 'ready', options: ['Marie Curie in a lab'] } },
  })
  const res = await runSetSlot(
    { slot: 'marie', mode: 'kind', gender: ['woman'] },
    canceled.adapter,
    { refreshSlot: async () => null },
  )
  assert.match(res, /reloaded slot isn't ready yet/)
  assert.doesNotMatch(res, /slot="marie"/)
})
