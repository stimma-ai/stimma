import assert from 'node:assert/strict'
import test from 'node:test'
import {
  slotWays, hasWayChoice, clearMode, setAgeRange, ageItems,
  addOwn, addValue, dropVariant, inPlayCount, poolWithout, slotFailed, listChoiceAt, readChoices, setPicked, carriedIds, editedIds, keptThroughEdit, followId, carryChoices, cleanState, clearSeed, isChanged, keptPieces, lineOf, lookOf,
  numberRepeats, optionsOf, pickedYears, resetState, rowValue, shownVariants, toggleGender, toggleHeritage, toggleRegion, toggleStage,
  toggleValue, toggleYear, wireState, setMode, modeOf, chosenModes, slotIdsOf,
} from './programChoices.ts'
import type { ChoicePool, ProgramSlot } from './programWire.ts'

const ready: Pick<ProgramSlot, 'state'> = { state: 'ready' }
const descent = {
  list: 'person.ethnicity', label: 'Descent', browse: 'region',
  parts: [{ id: 'East Asia', values: ['Korean', 'Japanese', 'Chinese'] }, { id: 'Northern Europe', values: ['Swedish', 'Danish'] }],
}
const pool: ChoicePool = {
  kind: 'variants', state: 'ready', options: [],
  variants: [
    { text: 'young woman of Korean descent with a sharp bob', seeds: { descent: 'Korean', gender: 'woman' } },
    { text: 'young woman of Swedish descent with a bleached crop', seeds: { descent: 'Swedish', gender: 'trans woman' } },
    { text: 'young woman of Japanese descent with a silver bob', seeds: { descent: 'Japanese', gender: 'trans woman' } },
    { text: 'young woman with freckles', own: true },
  ],
  person: {
    descent,
    gender: { list: 'person.gender', label: 'Gender', options: ['woman', 'trans woman'] },
    age: {
      list: 'person.age_band', label: 'Age', options: ['young adult', 'middle-aged'],
      stages: [{ id: 'young adult', label: 'Young adult', span: [18, 35], years: [18, 19, 20, 24, 35] }, { id: 'middle-aged', label: 'Middle-aged', span: [35, 54], years: [35, 40, 54] }],
    },
  },
}
const [korean, swedish, japanese] = pool.variants!.map(v => v.text)

const numericPool: ChoicePool = {
  ...pool,
  variants: [24, 25, 29, 30, 34, 35, 39, 40].map(y => ({ text: `age ${y}`, seeds: { age: `${y}-year-old` } })),
  person: { ...pool.person, age: {
    list: 'person.age_band', label: 'Age', options: ['18-24', '25-29', '30-34', '35-39'],
    stages: [[18, 24], [25, 29], [30, 34], [35, 39]].map(([lo, hi]) => ({
      id: `${lo}-${hi}`, label: `${lo}–${hi}`, span: [lo, hi] as [number, number],
      years: Array.from({ length: hi - lo + 1 }, (_, i) => lo + i),
    })),
    legacy_stages: { 'young adult': Array.from({ length: 22 }, (_, i) => i + 18) },
  } },
}

test('numeric bands and custom ranges filter both endpoints and preserve other filters', () => {
  const s = setAgeRange({ seeds: { gender: { values: ['woman'] } }, add: ['mine'] }, 28, 35, numericPool)
  assert.deepEqual(s?.seeds?.age, { years: [28, 29, 30, 31, 32, 33, 34, 35] })
  assert.deepEqual(s?.seeds?.gender, { values: ['woman'] })
  assert.deepEqual(s?.add, ['mine'])
  const range = setAgeRange(null, 28, 35, numericPool)
  assert.deepEqual(shownVariants(numericPool, range).map(v => v.text), ['age 29', 'age 30', 'age 34', 'age 35'])
  assert.deepEqual(ageItems(range, numericPool.person?.age), ['28–35'])
  for (const [lo, hi] of [[17, 25], [35, 40], [30, 29], [20.5, 24], [-1, 24], [80, 111]]) {
    assert.equal(setAgeRange(null, lo, hi, numericPool), undefined)
  }
  const band = toggleStage(null, '30-34', numericPool)
  assert.deepEqual(shownVariants(numericPool, band).map(v => v.text), ['age 30', 'age 34'])
})

test('legacy ages keep their exact coverage and can be edited with numeric bands', () => {
  const saved = { seeds: { age: { values: ['young adult'] } } }
  assert.deepEqual(ageItems(saved, numericPool.person?.age), ['18–39'])
  assert.equal(shownVariants(numericPool, saved).length, 7)
  const withoutBand = toggleStage(saved, '30-34', numericPool)
  assert.deepEqual(pickedYears(withoutBand?.seeds, numericPool.person?.age),
    Array.from({ length: 22 }, (_, i) => i + 18).filter(y => y < 30 || y > 34))
  assert.deepEqual(toggleYear(saved, 30, numericPool)?.seeds?.age?.years,
    Array.from({ length: 22 }, (_, i) => i + 18).filter(y => y !== 30))
  assert.deepEqual(saved, { seeds: { age: { values: ['young adult'] } } })
})

test('a state is stored lean: empties dropped, off alone with the user’s own', () => {
  assert.equal(cleanState({ values: [], seeds: { descent: { values: [], groups: { region: [] } } } }), null)
  assert.deepEqual(cleanState({ off: true, values: ['x'], add: ['mine'] }), { off: true, add: ['mine'] })
  assert.deepEqual(cleanState({ values: ['a', 'a', ' '], seeds: { gender: { values: ['woman'] } } }), { values: ['a'], seeds: { gender: { values: ['woman'] } } })
  // Where a pin came from holds only for a single pin.
  assert.deepEqual(cleanState({ values: ['a'], from: 7 }), { values: ['a'], from: 7 })
  assert.deepEqual(cleanState({ values: ['a', 'b'], from: 7 }), { values: ['a', 'b'] })
  assert.deepEqual(wireState({ values: ['a'], from: 7 }), { values: ['a'] })
})

test('a choice saved as the slot’s own words is read as no choice', () => {
  const old = { light: { as_written: true }, woman: { as_written: true, add: ['mine'] }, cup: { values: ['a mug'] } } as any
  assert.deepEqual(readChoices(old), { woman: { add: ['mine'] }, cup: { values: ['a mug'] } })
  assert.equal(cleanState({ as_written: true } as any), null)
  const fine = { cup: { values: ['a mug'] } }
  assert.equal(readChoices(fine), fine)
  assert.deepEqual(readChoices(null), {})
})

test('pinning adds and removes; any; the user’s own stay', () => {
  let s = toggleValue(null, korean)
  assert.deepEqual(s, { values: [korean] })
  s = toggleValue(s, swedish)
  assert.deepEqual(s, { values: [korean, swedish] })
  assert.deepEqual(toggleValue(s, korean), { values: [swedish] })
  // Pinning brings a slot left out back.
  assert.deepEqual(toggleValue({ off: true }, korean), { values: [korean] })
  assert.deepEqual(addOwn({ values: [korean] }, ' a tall one '), { values: [korean, 'a tall one'], add: ['a tall one'] })
  assert.deepEqual(resetState({ values: [korean], add: ['mine'] }), { add: ['mine'] })
  assert.ok(!isChanged({ add: ['mine'] }) && isChanged({ values: [korean] }) && isChanged({ seeds: { gender: { values: ['woman'] } } }))
})

test('a range or the matches set together, the way the first was left; Use adds once', () => {
  const s = { values: [korean], seeds: { gender: { values: ['woman'] } }, add: ['mine'] }
  assert.deepEqual(setPicked(s, [korean, swedish, japanese], true), { values: [korean, swedish, japanese], seeds: s.seeds, add: ['mine'] })
  assert.deepEqual(setPicked({ values: [korean, swedish, japanese] }, [swedish, japanese], false), { values: [korean] })
  assert.equal(setPicked({ values: [korean] }, [korean], false), null)
  assert.deepEqual(addValue({ values: [korean] }, swedish), { values: [korean, swedish] })
  assert.deepEqual(addValue({ values: [korean] }, korean), { values: [korean] })
})

test('how many are in play: the picks, or the variants the seeds match, of the pool', () => {
  assert.equal(inPlayCount(pool, null, 4), null)
  assert.deepEqual(inPlayCount(pool, { values: [korean, swedish] }, 4), { of: 2, total: 4 })
  assert.deepEqual(inPlayCount(pool, { seeds: { gender: { values: ['trans woman'] } } }, 4), { of: 2, total: 4 })
})

test('descent: a region picked whole takes over its heritages; un-picking one in it keeps the rest', () => {
  let s = toggleHeritage(null, 'Korean', pool)
  assert.deepEqual(s, { seeds: { descent: { values: ['Korean'] } } })
  s = toggleRegion(s, 'East Asia', pool)
  assert.deepEqual(s, { seeds: { descent: { groups: { region: ['East Asia'] } } } })
  s = toggleHeritage(s, 'Japanese', pool)
  assert.deepEqual(s, { seeds: { descent: { values: ['Korean', 'Chinese'] } } })
  assert.equal(clearSeed(s, 'descent', pool), null)
  // Partly picked, the region's box picks it whole; picking its last heritage does the same.
  assert.deepEqual(toggleRegion(s, 'East Asia', pool), { seeds: { descent: { groups: { region: ['East Asia'] } } } })
  assert.deepEqual(toggleHeritage(s, 'Japanese', pool, true), { seeds: { descent: { groups: { region: ['East Asia'] } } } })
  assert.deepEqual(toggleHeritage(s, 'Japanese', pool), { seeds: { descent: { values: ['Korean', 'Chinese', 'Japanese'] } } })
  // Where the slot allows one heritage of a region, picking it takes the region; un-picking clears.
  const one: ChoicePool = { ...pool, person: { ...pool.person!, descent: { ...pool.person!.descent!, fits: ['Korean', 'Swedish', 'Danish'] } } }
  const k = toggleHeritage(null, 'Korean', one, true)
  assert.deepEqual(k, { seeds: { descent: { groups: { region: ['East Asia'] } } } })
  assert.equal(toggleHeritage(k, 'Korean', one, true), null)
})

test('age: a stage picked whole covers its years; a year inside it narrows the stage to that year', () => {
  let s = toggleYear(null, 24, pool)
  assert.deepEqual(s, { seeds: { age: { years: [24] } } })
  s = toggleStage(s, 'young adult', pool)
  assert.deepEqual(s, { seeds: { age: { values: ['young adult'] } } })
  s = toggleStage(s, 'middle-aged', pool)
  assert.deepEqual(pickedYears(s!.seeds, pool.person!.age), [18, 19, 20, 24, 35, 40, 54])
  // 35 is in both stages: it narrows both to it.
  s = toggleYear(s, 35, pool)
  assert.deepEqual(s, { seeds: { age: { years: [35] } } })
  assert.equal(clearSeed(s, 'age', pool), null)
  // A pick lists the variants whose recorded age it covers.
  const aged: ChoicePool = { ...pool, variants: [{ text: 'a', seeds: { age: '24-year-old' } }, { text: 'b', seeds: { age: '40-year-old' } }, { text: 'c' }] }
  assert.deepEqual(shownVariants(aged, { seeds: { age: { values: ['middle-aged'] } } }).map(v => v.text), ['b'])
})

test('a seed pick drops pins it rules out, keeps the user’s own, and the picker lists what matches', () => {
  const s = toggleGender({ values: [korean, swedish, 'young woman with freckles'] }, 'trans woman', pool)
  assert.deepEqual(s, { values: [swedish, 'young woman with freckles'], seeds: { gender: { values: ['trans woman'] } } })
  assert.deepEqual(shownVariants(pool, { seeds: { gender: { values: ['trans woman'] } } }).map(v => v.text), [swedish, japanese, 'young woman with freckles'])
  assert.deepEqual(shownVariants(pool, { seeds: { descent: { groups: { region: ['East Asia'] } } } }).map(v => v.text), [korean, japanese, 'young woman with freckles'])
  // A pin kept from an image the pool doesn't hold leads the list.
  assert.deepEqual(shownVariants(pool, { values: ['an older variant'] }).map(v => v.text)[0], 'an older variant')
})

test('how a slot shows: writing, varying, restricted, its words when it can’t vary', () => {
  assert.equal(lookOf(null, null), 'writing')
  assert.equal(lookOf({ state: 'reading' }, null), 'writing')
  assert.equal(lookOf({ state: 'writing' }, null), 'writing')
  assert.equal(lookOf(ready, null, { options: [], state: 'writing' }), 'writing')
  assert.equal(lookOf(ready, null, pool), 'varying')
  assert.equal(lookOf(ready, { values: [korean] }), 'restricted')
  assert.equal(lookOf(ready, { seeds: { gender: { values: ['woman'] } } }), 'restricted')
  assert.equal(lookOf({ state: 'as_written' }, null), 'words')
})

test('a row says the pool size, the picks as one or two then +N, or the words in quotes', () => {
  const slot = { state: 'ready' as const, words: 'dominant young woman' }
  assert.deepEqual(rowValue(slot, null, pool), { kind: 'varying', text: '4 options' })
  assert.deepEqual(rowValue(slot, null, { ...pool, more: true }), { kind: 'varying', text: '4 options', more: true })
  assert.deepEqual(rowValue({ state: 'as_written', words: 'dominant young woman' }, null, pool), { kind: 'words', text: '“dominant young woman”', failed: true })
  assert.deepEqual(rowValue({ state: 'writing', words: 'x' }, null, null), { kind: 'writing' })
  const picked = rowValue(slot, { seeds: { age: { values: ['young adult'], years: [40] }, gender: { values: ['trans woman'] }, descent: { values: ['Korean', 'Irish', 'Samoan'] } } }, pool)
  assert.deepEqual(picked, { kind: 'restricted', lines: [{ shown: 'Young adult, 40', more: 0 }, { shown: 'Trans woman', more: 0 }, { shown: 'Korean, Irish', more: 1 }] })
  assert.deepEqual(lineOf(['24', '31']), { shown: '24, 31 years old', more: 0 })
})

test('the slot’s own words in a variant are found for showing quieter', () => {
  const pieces = (t: string, w: string, keep?: string[]) => keptPieces(t, w, keep).map(p => (p.kept ? `[${p.t}]` : p.t)).join('')
  assert.equal(pieces('freckled dominant young woman with copper curls', 'dominant young woman'), 'freckled [dominant young woman] with copper curls')
  // The category word was replaced by a kind of it: the rest still shows.
  assert.equal(pieces('a white cardigan slightly open in the front', 'clothing slightly open in the front'), 'a white cardigan [slightly open in the front]')
  assert.equal(pieces('mirror selfie in a smudged mirror', 'type of selfie'), 'mirror [selfie] in a smudged mirror')
  // The server's runs, when it names them; a hyphen reads as a space.
  assert.equal(pieces('a sun-lit room', 'sun lit room', ['sun lit']), 'a [sun-lit] room')
  assert.equal(pieces('nothing alike', 'room'), 'nothing alike')
  // A slot that is only its category word keeps none of it: nothing reads quieter.
  assert.equal(pieces('warm lighting from a lamp', 'lighting', []), 'warm lighting from a lamp')
})

test('options: a slot’s variant texts, a list’s options, the user’s own first', () => {
  assert.deepEqual(optionsOf({ id: 'w', kind: 'variants', label: 'W', slot: 'w' }, pool, { add: ['mine'] }).slice(0, 2), ['mine', korean])
  assert.deepEqual(optionsOf({ id: 'list1', kind: 'pick', label: 'Season', source: 'list', options: ['summer', 'autumn'] }, null), ['summer', 'autumn'])
})

test('choices follow their slots through an edit, by `was`', () => {
  const prev = { key: 'k1', slots: [{ id: 'mug_2', n: 2, kind: 'free' as const, label: 'Mug', words: 'mug' }], choices: [{ id: 'mug_2', kind: 'variants' as const, label: 'Mug', slot: 'mug_2' }] }
  const next = { from: 'k1', slots: [{ id: 'mug', n: 1, kind: 'free' as const, label: 'Mug', words: 'mug', was: 'mug_2' }], choices: [{ id: 'mug', kind: 'variants' as const, label: 'Mug', slot: 'mug' }] }
  const ids = carriedIds(prev, next)
  assert.deepEqual(ids, { mug_2: 'mug' })
  assert.deepEqual(carryChoices({ mug_2: { values: ['blue mug'] } }, ids, prev, next), { mug: { values: ['blue mug'] } })
  assert.equal(carriedIds(prev, { ...next, from: 'other' }), null)
})

test('a slot whose words were edited keeps the picks that aren’t words, not its variants', () => {
  const prev = { key: 'k1', slots: [{ id: 'man', n: 1, kind: 'person' as const, label: 'Man', words: 'man' }], choices: [{ id: 'man', kind: 'variants' as const, label: 'Man', slot: 'man' }] }
  const next = { from: 'k1', slots: [{ id: 'fit_man', n: 1, kind: 'person' as const, label: 'Fit Man', words: 'fit man', edited: 'man' }], choices: [{ id: 'fit_man', kind: 'variants' as const, label: 'Fit Man', slot: 'fit_man' }] }
  // not the same part: its variants and More like these don't follow it
  assert.deepEqual(carriedIds(prev, next), {})
  assert.deepEqual(editedIds(prev, next), { man: 'fit_man' })
  assert.deepEqual(editedIds(prev, { ...next, from: 'other' }), {})
  const seeds = { descent: { values: ['Korean'] }, age: { years: [30] }, gender: { values: ['man'] } }
  assert.deepEqual(keptThroughEdit({ values: ['a tall man'], add: ['my man'], seeds, mode: 'kind', from: 2 }), { seeds, mode: 'kind' })
  assert.deepEqual(keptThroughEdit({ off: true, add: ['my man'] }), { off: true })
  assert.equal(keptThroughEdit({ values: ['a tall man'] }), null)
  assert.equal(keptThroughEdit(null), null)
})

test('repeated labels are numbered in order', () => {
  const s = (id: string, n: number) => ({ id, n, kind: 'person' as const, label: 'Friend', words: 'friend' })
  assert.deepEqual(numberRepeats([s('a', 1), s('b', 2)]).map(x => x.label), ['Friend 1', 'Friend 2'])
})

test('a list in the text is its list choice: same place and options, else the one with those options', () => {
  const list = (id: string, options: string[]) => ({ id, kind: 'pick' as const, label: id, source: 'list' as const, options })
  const choices = [{ id: 'w', kind: 'variants' as const, label: 'W', slot: 'w' }, list('list1', ['a', 'b']), list('list2', ['c', 'd'])]
  assert.equal(listChoiceAt([{ items: ['a', 'b'] }, { items: ['c', 'd'] }], choices, 2)?.id, 'list2')
  // A list typed before them: found by its options.
  assert.equal(listChoiceAt([{ items: ['x', 'y'] }, { items: ['a', 'b'] }, { items: ['c', 'd'] }], choices, 3)?.id, 'list2')
  // Just typed, or edited since it was read: none yet.
  assert.equal(listChoiceAt([{ items: ['x', 'y'] }], choices, 1), null)
})


test('a late More like these follows its slot through an edit, and is dropped when the slot is gone', () => {
  const two = {
    key: 'k1', choices: [{ id: 'mug', kind: 'variants', label: 'Mug' }, { id: 'mug_2', kind: 'variants', label: 'Mug' }],
    slots: [{ id: 'mug', n: 1, words: 'mug', ...ready }, { id: 'mug_2', n: 2, words: 'mug', ...ready }],
  } as any
  assert.equal(followId('mug', two, two), 'mug')
  // the first <mug> deleted: the survivor is `mug` now, and was `mug_2`
  const one = { key: 'k2', from: 'k1', choices: [{ id: 'mug', kind: 'variants', label: 'Mug' }],
                slots: [{ id: 'mug', n: 1, words: 'mug', was: 'mug_2', ...ready }] } as any
  assert.equal(followId('mug', two, one), null)       // the deleted slot's batch goes nowhere
  assert.equal(followId('mug_2', two, one), 'mug')    // the survivor's batch follows it
  const later = { ...one, key: 'k3', from: 'k2' }
  assert.equal(followId('mug_2', two, later), null)   // moved on further: dropped
  assert.equal(followId('mug', null, two), null)
})

test('a slot that couldn’t be varied is told apart from the user’s own choice of its words', () => {
  // Its reading failed (the slot says so), or its variants did (the pool says so).
  assert.equal(slotFailed({ state: 'as_written' }, null), true)
  assert.equal(slotFailed(ready, null, { options: [], state: 'as_written' }), true)
  assert.equal(lookOf(ready, null, { options: [], state: 'as_written' }), 'words')
  // Left as its words by the user (an older choice): its words, but nothing failed.
  assert.equal(slotFailed(ready, { off: true }, pool), false)
  assert.deepEqual(rowValue({ state: 'ready', words: 'pet' }, { off: true }, pool), { kind: 'words', text: '“pet”' })
  // Varying, written, or being written again after Try again: nothing failed.
  assert.equal(slotFailed(ready, null, pool), false)
  assert.equal(slotFailed({ state: 'writing' }, null, { options: [], state: 'writing' }), false)
  assert.equal(slotFailed(null, null), false)
})

test('a removed variant leaves the picks, the user’s own and the pool shown', () => {
  assert.deepEqual(dropVariant({ values: [korean, 'own one'], add: ['own one'] }, korean), { values: ['own one'], add: ['own one'] })
  assert.deepEqual(dropVariant({ values: ['own one'], add: ['own one'] }, 'own one'), null)
  assert.deepEqual(dropVariant({ seeds: { gender: { values: ['woman'] } } }, korean), { seeds: { gender: { values: ['woman'] } } })
  assert.equal(dropVariant(null, korean), null)
  const p = { ...pool, options: pool.variants!.map(v => v.text) }
  const out = poolWithout(p, korean)
  assert.equal(out.variants!.length, pool.variants!.length - 1)
  assert.ok(!out.options.includes(korean) && !out.variants!.some(v => v.text === korean))
  assert.deepEqual(poolWithout({ options: ['a', 'b'] }, 'a'), { options: ['b'] })
})

test('Add Detail or Add Variety by mode stays with the slot through its picks, and starts it over', () => {
  assert.deepEqual(setMode({ values: ['a'], add: ['mine'], seeds: { gender: { values: ['woman'] } } }, 'one'), { add: ['mine'], mode: 'one' })
  assert.deepEqual(setMode(null, 'kind'), { mode: 'kind' })
  assert.deepEqual(cleanState({ mode: 'one' }), { mode: 'one' })
  assert.deepEqual(cleanState({ mode: 'bogus' as any }), null)
  assert.deepEqual(toggleValue({ mode: 'one' }, 'a'), { values: ['a'], mode: 'one' })
  assert.deepEqual(resetState({ values: ['a'], mode: 'one' }), { mode: 'one' })
  assert.deepEqual(cleanState({ off: true, mode: 'kind' }), { off: true, mode: 'kind' })
  assert.equal(isChanged({ mode: 'one' }), false)
  assert.equal(lookOf(ready, { mode: 'one' }), 'varying')
  assert.equal(modeOf({ one: true }, null), 'one')
  assert.equal(modeOf({ one: true }, { mode: 'kind' }), 'kind')
  assert.equal(modeOf({}, undefined), 'kind')
  assert.deepEqual(chosenModes({ a: { mode: 'one' }, b: { values: ['x'] }, c: { mode: 'kind' } }), { a: 'one', c: 'kind' })
  assert.deepEqual(wireState({ mode: 'one', from: 3, values: ['a'] }), { mode: 'one', values: ['a'] })
})

test('a slot just made is named as the server names it', () => {
  assert.deepEqual(slotIdsOf(['Central Park', 'young woman', 'young woman', '1girl', '!!'], 0), ['central_park', 'young_woman', 'young_woman_2', 'slot_1girl', 'slot'])
  assert.deepEqual(slotIdsOf(['list1'], 1), ['list1_2'])
})

test('a slot’s way in its row: Add Detail or Add Variety, and what the other does', () => {
  // Words with a wider kind (<short bob>, <woman>): Add Detail; Add Variety writes their kind.
  assert.deepEqual(slotWays({ state: 'ready' }, null, 'hairstyle'), { way: 'detail', detail: null, variety: 'rewrite' })
  // Nothing wider (<person>), or not known yet: Add Detail only, and no way control.
  for (const kind of ['', '  ', null, undefined]) {
    const w = slotWays({ state: 'ready' }, null, kind)
    assert.deepEqual(w, { way: 'detail', detail: null, variety: null })
    assert.equal(hasWayChoice(w), false)
  }
  assert.equal(hasWayChoice(slotWays({ state: 'ready' }, null, 'hairstyle')), true)
  // Read as one specific thing (<Eiffel Tower>): Add Detail; Add Variety sets 'kind', with or
  // without a wider kind.
  for (const kind of ['landmark', '', undefined]) {
    assert.deepEqual(slotWays({ state: 'ready', one: true }, null, kind), { way: 'detail', detail: null, variety: 'kind' })
  }
  // Stored 'kind' is Add Variety, whatever the slot reads as now (a person gets no kind_of,
  // a slot being read again has no reading yet, its words have nothing wider); Add Detail clears it.
  for (const slot of [{ state: 'ready', kind_of: 'landmark' }, { state: 'reading' }, { state: 'ready' }, { state: 'ready', one: true }, null] as const) {
    const w = slotWays(slot as any, { mode: 'kind' }, '')
    assert.deepEqual(w, { way: 'any', detail: 'clear', variety: null })
    assert.equal(hasWayChoice(w), true)
  }
  // An old stored 'one' (made by Add Detail before only the menu stored a mode): Add Detail,
  // and Add Variety sets 'kind', even on a kind the reader reads as no one thing (<woman>).
  assert.deepEqual(slotWays({ state: 'ready', one: true }, { mode: 'one' }), { way: 'detail', detail: null, variety: 'kind' })
  assert.deepEqual(slotWays({ state: 'ready' }, { mode: 'one' }, ''), { way: 'detail', detail: null, variety: 'kind' })
  assert.deepEqual(slotWays(null, null), { way: 'detail', detail: null, variety: null })
  // The reported case: <woman> stored 'one', Add Variety, then read again with no kind_of and
  // no 'one': it stays Add Variety (it fell back to Add Detail and a rewrite before).
  const varied = setMode({ mode: 'one' }, slotWays({ state: 'ready' }, { mode: 'one' }).variety as 'kind')
  assert.equal(slotWays({ state: 'ready' }, varied).way, 'any')
  // Add Detail after Add Variety: the stored mode goes, the user's own variants stay.
  assert.equal(clearMode({ mode: 'kind', values: ['a'] }), null)
  assert.deepEqual(clearMode({ mode: 'kind', add: ['mine'], values: ['mine'] }), { add: ['mine'] })
  assert.equal(clearMode(null), null)
})
