/**
 * What the user chose for a prompt's slots, and what follows from it: how a slot shows in the
 * text, what its line under the prompt says, which variants its picker lists. Pure, so it
 * tests without a DOM.
 *
 * A slot is one choice (its id is the slot's). Nothing starts chosen: the slot draws from its
 * whole pool of variants. The user can pin variants (`values`), or, for a person, pick seeds
 * from the comprehensive lists (age, gender, descent), which steer the draw and the next
 * writes. A `{a|b}` list of the user's own is a choice too, with its options as values.
 */

import type {
  AgePicker, ChoicePool, ChoiceSeeds, ChoiceState, DescentPicker, PreparedProgram, ProgramChoice, ProgramChoices, ProgramSlot, SlotMode, Variant,
} from './programWire.ts'

type Person = ChoicePool['person']

const uniq = (xs: unknown[] | undefined) => [...new Set((xs || []).filter((x): x is string => typeof x === 'string' && !!x.trim()))]

/** The seeds as stored: empty parts dropped. Null when nothing is picked. */
function cleanSeeds(seeds: ChoiceSeeds | null | undefined): ChoiceSeeds | null {
  if (!seeds) return null
  const values = uniq(seeds.descent?.values)
  const region = uniq(seeds.descent?.groups?.region)
  const gender = uniq(seeds.gender?.values)
  const stages = uniq(seeds.age?.values)
  const years = [...new Set((seeds.age?.years || []).filter(y => Number.isInteger(y) && y >= 0))].sort((a, b) => a - b)
  const out: ChoiceSeeds = {}
  if (values.length || region.length) out.descent = { ...(values.length ? { values } : {}), ...(region.length ? { groups: { region } } : {}) }
  if (gender.length) out.gender = { values: gender }
  if (stages.length || years.length) out.age = { ...(stages.length ? { values: stages } : {}), ...(years.length ? { years } : {}) }
  return Object.keys(out).length ? out : null
}

/** A state as stored: empty parts dropped; `off` alone with the user's own variants; `from`
    only on a single pin. Null when nothing is left. A choice of the slot's own words saved
    before (`as_written`) is no choice: it is dropped, so the slot varies again. */
export function cleanState(raw: ChoiceState | null | undefined): ChoiceState | null {
  if (!raw) return null
  const { as_written: _old, ...s } = raw as ChoiceState & { as_written?: unknown }
  const add = uniq(s.add)
  const own = {
    ...(add.length ? { add } : {}),
    ...(s.mode === 'one' || s.mode === 'kind' ? { mode: s.mode } : {}),
  }
  if (s.off) return { off: true, ...own }
  const values = uniq(s.values)
  const seeds = cleanSeeds(s.seeds)
  const from = values.length === 1 && typeof s.from === 'number' && !seeds ? { from: s.from } : {}
  const out: ChoiceState = {
    ...(values.length ? { values } : {}),
    ...(seeds ? { seeds } : {}),
    ...own,
    ...from,
  }
  return Object.keys(out).length ? out : null
}

/** Choices as saved (or carried from an earlier prompt), as they are read: a choice saved as
    the slot's own words (`as_written`, before that choice went) becomes no choice. The same
    object back when there is none. */
export function readChoices(saved: ProgramChoices | null | undefined): ProgramChoices {
  if (!saved) return {}
  const old = Object.entries(saved).filter(([, s]) => s && 'as_written' in (s as object))
  if (!old.length) return saved
  const out: ProgramChoices = { ...saved }
  for (const [id, s] of old) {
    const clean = cleanState(s)
    if (clean) out[id] = clean
    else delete out[id]
  }
  return out
}

/** What is sent for a state: as stored, without what only the editor uses (`from`). */
export function wireState(s: ChoiceState): ChoiceState {
  const { from: _from, ...rest } = s
  return rest
}

export function hasSeeds(s: ChoiceState | null | undefined): boolean {
  return !!cleanSeeds(s?.seeds)
}

/** The user changed what the choice draws (their own variants alone change nothing). */
export function isChanged(s: ChoiceState | null | undefined): boolean {
  return !!s && (!!s.off || !!s.values?.length || hasSeeds(s))
}

/** Back to how the choice starts; the user's own variants, and the way it varies, stay. */
export function resetState(s: ChoiceState | null | undefined): ChoiceState | null {
  const kept = own(s)
  return Object.keys(kept).length ? kept : null
}

/** What a choice keeps through any pick: the user's own variants and the way it varies. */
const own = (s: ChoiceState | null | undefined): ChoiceState => ({
  ...(s?.add?.length ? { add: s.add } : {}),
  ...(s?.mode ? { mode: s.mode } : {}),
})

/** Set the slot's mode, 'one' or 'kind' (its pool is written again that way); the picks go with the old
    pool, the user's own variants stay. */
export function setMode(s: ChoiceState | null | undefined, mode: SlotMode): ChoiceState | null {
  return cleanState({ ...(s?.add?.length ? { add: s.add } : {}), mode })
}

/** How a slot varies now: the user's choice, else the reader's reading. */
export function modeOf(slot: Pick<ProgramSlot, 'one'> | null | undefined, s: ChoiceState | null | undefined): SlotMode {
  return s?.mode ?? (slot?.one ? 'one' : 'kind')
}

/** Back to the reader's own reading of the slot: the user's mode goes, with the picks of the
    pool it wrote; the user's own variants stay. */
export function clearMode(s: ChoiceState | null | undefined): ChoiceState | null {
  return s?.add?.length ? cleanState({ add: s.add }) : null
}

/** A slot's way in its row: Add Detail ('detail') or Add Variety ('any'), and what choosing the
    other does. Only the user's choice in the way menu is stored: Add Variety is the way exactly
    when the stored mode is 'kind', and Add Detail then clears it ('clear': back to the reader's
    reading). Otherwise it is Add Detail, and Add Variety sets 'kind' on a slot read as one
    specific thing (`<Eiffel Tower>`, or one stored as 'one' the old way), or else writes the
    words' wider kind in their place ('rewrite': `<short bob>` becomes `<hairstyle>`, `<woman>`
    becomes `<person>`) when there is one (`kind`, from /suggest-kind). With none (`<person>`, or
    not known yet) there is no other way: `variety` is null, and the row shows no way control
    (`hasWayChoice`), since Add Detail is what every slot does. */
export function slotWays(slot: Pick<ProgramSlot, 'one'> | null | undefined, s: ChoiceState | null | undefined, kind?: string | null):
  { way: 'detail' | 'any'; detail: 'clear' | null; variety: 'kind' | 'rewrite' | null } {
  if (s?.mode === 'kind') return { way: 'any', detail: 'clear', variety: null }
  const variety = s?.mode === 'one' || slot?.one ? 'kind' : kind?.trim() ? 'rewrite' : null
  return { way: 'detail', detail: null, variety }
}

/** Whether a slot's row offers a way at all: Add Variety is current, or can be chosen. */
export const hasWayChoice = (w: ReturnType<typeof slotWays>) => w.way === 'any' || w.variety !== null

/** {slot id: mode} for every choice that has one: what a prepare is read with. */
export function chosenModes(states: ProgramChoices): Record<string, SlotMode> {
  const out: Record<string, SlotMode> = {}
  for (const [id, s] of Object.entries(states)) if (s?.mode === 'one' || s?.mode === 'kind') out[id] = s.mode
  return out
}

/** Each slot's id in a prompt as typed, as the server gives them (slots.slot_ids): its words
    slugged, a repeat `_2`, never a list's id. Only for naming a slot just made. */
export function slotIdsOf(slotWords: string[], listCount: number): string[] {
  const used = new Set(Array.from({ length: listCount }, (_, i) => `list${i + 1}`))
  return slotWords.map(w => {
    let base = w.toLowerCase().replace(/[^a-z0-9]+/g, '_').replace(/^_+|_+$/g, '') || 'slot'
    if (!/^[a-z]/.test(base)) base = `slot_${base}`
    let id = base
    for (let k = 2; used.has(id); k++) id = `${base}_${k}`
    used.add(id)
    return id
  })
}
const seedsOf = (s: ChoiceState | null | undefined) => (s?.seeds && !s.off ? { seeds: s.seeds } : {})

/** Pin a variant, or un-pin it. Choosing brings a slot left out back. */
export function toggleValue(s: ChoiceState | null | undefined, text: string): ChoiceState | null {
  const values = s?.off ? [] : [...(s?.values || [])]
  const i = values.indexOf(text)
  if (i >= 0) values.splice(i, 1)
  else values.push(text)
  return cleanState({ values, ...seedsOf(s), ...own(s) })
}

/** Set these variants picked or not, together (a shift-click range, Select all): the rest of
    the picks, the seeds and the user's own stay. */
export function setPicked(s: ChoiceState | null | undefined, texts: string[], on: boolean): ChoiceState | null {
  const values = (s?.off ? [] : s?.values || []).filter(v => !texts.includes(v))
  return cleanState({ ...seedsOf(s), ...own(s), values: on ? [...values, ...texts] : values })
}

/** Add this variant to the picks (Use from an image); already picked, nothing changes. */
export function addValue(s: ChoiceState | null | undefined, text: string): ChoiceState | null {
  if (!s?.off && s?.values?.includes(text)) return cleanState(s)
  return setPicked(s, [text], true)
}

/** A variant removed from the slot: no longer pinned, nor one of the user's own. */
export function dropVariant(s: ChoiceState | null | undefined, text: string): ChoiceState | null {
  if (!s) return null
  return cleanState({ ...s, values: (s.values || []).filter(v => v !== text), add: (s.add || []).filter(v => v !== text) })
}

/** Undo only this drop, keeping later edits to the slot. */
export function restoreVariant(now: ChoiceState | undefined, before: ChoiceState | null, text: string): ChoiceState | null {
  return cleanState({
    ...now,
    add: before?.add?.includes(text) ? [...(now?.add || []), text] : now?.add,
    values: before?.values?.includes(text) ? [...(now?.values || []), text] : now?.values,
  })
}

/** A pool with one variant gone (shown at once, before /pools reads back). */
export function poolWithout(pool: ChoicePool, text: string): ChoicePool {
  return { ...pool, ...(pool.variants ? { variants: pool.variants.filter(v => v.text !== text) } : {}), options: pool.options.filter(o => o !== text) }
}

/** Add the user's own variant and pin it. */
export function addOwn(s: ChoiceState | null | undefined, text: string): ChoiceState | null {
  const v = text.trim()
  if (!v) return cleanState(s)
  const base = s?.off ? {} : s || {}
  return cleanState({ ...base, add: [v, ...(s?.add || []).filter(x => x !== v)], values: [...(base.values || []).filter(x => x !== v), v] })
}

// Seeds (a person's age, gender and descent) ------------------------------------------------

/** Every heritage the picked seeds allow ([] when no descent is picked). */
export function pickedHeritages(seeds: ChoiceSeeds | null | undefined, descent: DescentPicker | null | undefined): string[] {
  const out = new Set(seeds?.descent?.values || [])
  for (const r of seeds?.descent?.groups?.region || []) for (const h of descent?.parts.find(p => p.id === r)?.values || []) out.add(h)
  return [...out]
}

/** The year of an age list value as recorded in a variant's seeds ("24-year-old": 24, a
    newborn 0); null when it has none. */
export function yearOfAge(age: string | number | null | undefined): number | null {
  if (typeof age === 'number') return age
  if (!age) return null
  const m = /^(\d+)-year-old$/.exec(age.trim())
  if (m) return Number(m[1])
  return age.trim() === 'newborn' ? 0 : null
}

/** Every year the picked ages cover: the years of each picked stage, and the single years. */
export function pickedYears(seeds: ChoiceSeeds | null | undefined, age: AgePicker | null | undefined): number[] {
  const out = new Set(seeds?.age?.years || [])
  for (const id of seeds?.age?.values || []) for (const y of age?.stages.find(st => st.id === id)?.years || age?.legacy_stages?.[id] || []) out.add(y)
  return [...out].sort((a, b) => a - b)
}

/** Whether a variant is what the picked seeds ask for (as the server draws). A seed facet with
    nothing picked allows anything. */
function variantMatches(v: Variant, seeds: ChoiceSeeds | null | undefined, person: Person | null | undefined): boolean {
  const heritages = pickedHeritages(seeds, person?.descent)
  if (heritages.length && !heritages.includes(v.seeds?.descent || '')) return false
  const genders = seeds?.gender?.values || []
  if (genders.length && !genders.includes(v.seeds?.gender || '')) return false
  if (seeds?.age?.values?.length || seeds?.age?.years?.length) {
    const y = yearOfAge(v.seeds?.age)
    if (y === null || !pickedYears(seeds, person?.age).includes(y)) return false
  }
  return true
}

/** After a seed pick: pinned variants written for something the picks now rule out go, so a
    pin never contradicts the descent or gender the user just chose. A pin whose seeds aren't
    known (the user's own, kept from an image) stays. */
function dropConflicting(s: ChoiceState, pool: ChoicePool | null | undefined): ChoiceState {
  if (!s.values?.length) return s
  const byText = new Map((pool?.variants || []).map(v => [v.text, v]))
  const values = s.values.filter((t) => {
    const v = byText.get(t)
    return !v || v.own || variantMatches(v, s.seeds, pool?.person)
  })
  return { ...s, values }
}

export function withSeeds(s: ChoiceState | null | undefined, seeds: ChoiceSeeds, pool: ChoicePool | null | undefined): ChoiceState | null {
  const base: ChoiceState = s?.off ? { ...own(s) } : { ...(s || {}) }
  delete base.from
  return cleanState(dropConflicting({ ...base, seeds }, pool))
}

const flip = (xs: string[] | undefined, x: string) => (xs || []).includes(x) ? (xs || []).filter(v => v !== x) : [...(xs || []), x]

/** Pick a heritage, or un-pick it. In a region picked whole, un-picking one leaves the rest. */
export function toggleHeritage(s: ChoiceState | null | undefined, heritage: string, pool: ChoicePool | null | undefined, whole = false): ChoiceState | null {
  const descent = pool?.person?.descent
  const fits = descent?.fits?.length ? new Set(descent.fits) : null
  let values = [...(s?.seeds?.descent?.values || [])]
  let regions = [...(s?.seeds?.descent?.groups?.region || [])]
  const picked = descent?.parts.find(p => regions.includes(p.id) && p.values.includes(heritage))
  if (picked) {
    regions = regions.filter(r => r !== picked.id)
    values = uniq([...values, ...picked.values.filter(h => h !== heritage && (!fits || fits.has(h)))])
  } else {
    values = flip(values, heritage)
    // `whole`: every heritage of its region the slot allows now picked, the region is picked whole.
    const part = whole ? descent?.parts.find(p => p.values.includes(heritage)) : undefined
    const members = part ? part.values.filter(h => !fits || fits.has(h)) : []
    if (part && members.length && members.every(h => values.includes(h))) {
      regions = uniq([...regions, part.id])
      values = values.filter(h => !part.values.includes(h))
    }
  }
  return withSeeds(s, { ...(s?.seeds || {}), descent: { values, groups: { region: regions } } }, pool)
}

/** Pick a region whole, or un-pick it. Picked whole, its heritages picked one by one go.
 * Partly picked, it is picked whole. */
export function toggleRegion(s: ChoiceState | null | undefined, region: string, pool: ChoicePool | null | undefined): ChoiceState | null {
  const members = new Set(pool?.person?.descent?.parts.find(p => p.id === region)?.values || [])
  const regions = s?.seeds?.descent?.groups?.region || []
  const on = !regions.includes(region)
  const values = (s?.seeds?.descent?.values || []).filter(h => !on || !members.has(h))
  return withSeeds(s, { ...(s?.seeds || {}), descent: { values, groups: { region: flip(regions, region) } } }, pool)
}

export function toggleGender(s: ChoiceState | null | undefined, gender: string, pool: ChoicePool | null | undefined): ChoiceState | null {
  return withSeeds(s, { ...(s?.seeds || {}), gender: { values: flip(s?.seeds?.gender?.values, gender) } }, pool)
}

export function clearSeed(s: ChoiceState | null | undefined, which: 'descent' | 'gender' | 'age', pool: ChoicePool | null | undefined): ChoiceState | null {
  const seeds = { ...(s?.seeds || {}) }
  delete seeds[which]
  return withSeeds(s, seeds, pool)
}

/** Pick an age band whole, or un-pick it, including when its years were selected individually. */
export function toggleStage(s: ChoiceState | null | undefined, stage: string, pool: ChoicePool | null | undefined): ChoiceState | null {
  s = numericAgeState(s, pool)
  const stages = s?.seeds?.age?.values || []
  const inStage = new Set(pool?.person?.age?.stages.find(st => st.id === stage)?.years || [])
  const on = !stages.includes(stage) && ![...inStage].every(y => s?.seeds?.age?.years?.includes(y))
  const years = (s?.seeds?.age?.years || []).filter(y => !inStage.has(y))
  return withSeeds(s, { ...(s?.seeds || {}), age: { values: on ? [...stages, stage] : stages.filter(id => id !== stage), years } }, pool)
}

/** Pick a single year, or un-pick it. A year inside a stage picked whole narrows that stage
    to the year. */
export function toggleYear(s: ChoiceState | null | undefined, year: number, pool: ChoicePool | null | undefined): ChoiceState | null {
  s = numericAgeState(s, pool)
  const age = pool?.person?.age
  let stages = [...(s?.seeds?.age?.values || [])]
  let years = [...(s?.seeds?.age?.years || [])]
  const whole = stages.filter(id => age?.stages.find(st => st.id === id)?.years.includes(year))
  if (whole.length) {
    stages = stages.filter(id => !whole.includes(id))
    if (!years.includes(year)) years.push(year)
  } else years = years.includes(year) ? years.filter(y => y !== year) : [...years, year]
  return withSeeds(s, { ...(s?.seeds || {}), age: { values: stages, years } }, pool)
}

/** Convert a legacy selection to its original years only when the user edits age. */
function numericAgeState(s: ChoiceState | null | undefined, pool: ChoicePool | null | undefined): ChoiceState | null | undefined {
  const age = pool?.person?.age
  const old = (s?.seeds?.age?.values || []).filter(id => !age?.stages.some(st => st.id === id) && age?.legacy_stages?.[id])
  if (!old.length) return s
  return { ...s, seeds: { ...s?.seeds, age: {
    values: (s?.seeds?.age?.values || []).filter(id => !old.includes(id)),
    years: [...new Set([...(s?.seeds?.age?.years || []), ...old.flatMap(id => age!.legacy_stages![id])])],
  } } }
}

/** Replace the age filter with an inclusive range. Reject partial or unavailable ranges. */
export function setAgeRange(s: ChoiceState | null | undefined, lo: number, hi: number, pool: ChoicePool | null | undefined): ChoiceState | null | undefined {
  if (!Number.isInteger(lo) || !Number.isInteger(hi) || lo < 0 || hi > 110 || lo > hi) return undefined
  const allowed = new Set(pool?.person?.age?.stages.flatMap(st => st.years) || [])
  const years = Array.from({ length: hi - lo + 1 }, (_, i) => lo + i)
  if (!years.every(y => allowed.has(y))) return undefined
  return withSeeds(s, { ...(s?.seeds || {}), age: { years } }, pool)
}

// What the picker lists ------------------------------------------------------------------------

/** A slot's variants as its picker lists them: pinned texts the pool doesn't hold (kept from an
    image) first, then the pool; with seeds picked, only the variants that match them (the
    user's own always). */
export function shownVariants(pool: ChoicePool | null | undefined, s: ChoiceState | null | undefined): Variant[] {
  const all: Variant[] = pool?.variants || (pool?.options || []).map(text => ({ text }))
  const have = new Set(all.map(v => v.text))
  const extra = (s?.values || []).filter(t => !have.has(t)).map(text => ({ text, own: true }))
  const seeds = hasSeeds(s) ? s!.seeds : null
  const listed = seeds ? all.filter(v => v.own || (s?.values || []).includes(v.text) || variantMatches(v, seeds, pool?.person)) : all
  return [...extra, ...listed]
}

/** A choice's options: a slot's variant texts, a list's options, with the user's own first. */
export function optionsOf(c: ProgramChoice, pool: ChoicePool | null | undefined, s?: ChoiceState | null): string[] {
  const base = pool?.variants ? pool.variants.map(v => v.text) : pool?.options || c.options || []
  return uniq([...(s?.add || []), ...base, ...(s?.values || [])])
}

/** A variant in pieces, the runs of the slot's own words marked `kept`, so the picker can show
    them quieter than what the writer added. The server's `keep` names those runs (`[]`: none,
    the slot is only its category word); without it, the longest run of the slot's words the
    variant holds (display only: it decides nothing). */
export function keptPieces(text: string, words: string, keep?: string[] | null, also: string[] = []): Array<{ t: string; kept?: boolean }> {
  const find = (chunk: string): [number, number] | null => {
    const parts = chunk.trim().split(/[\s-]+/).filter(Boolean).map(w => w.replace(/[.*+?^${}()|[\]\\]/g, '\\$&'))
    if (!parts.length) return null
    const m = new RegExp(`(?<![\\w])${parts.join('[\\s-]+')}(?![\\w])`, 'i').exec(text)
    return m ? [m.index, m.index + m[0].length] : null
  }
  let spans: Array<[number, number]> = []
  if (Array.isArray(keep)) spans = keep.map(find).filter((x): x is [number, number] => !!x)
  else {
    const ws = words.trim().split(/\s+/).filter(Boolean)
    for (let len = ws.length; len > 0 && !spans.length; len--) {
      for (let i = 0; i + len <= ws.length; i++) {
        const run = ws.slice(i, i + len).join(' ')
        if (len === 1 && run.length < 4) continue
        const at = find(run)
        if (at) { spans = [at]; break }
      }
    }
  }
  for (const a of also) { const at = find(a); if (at) spans.push(at) }
  spans.sort((a, b) => a[0] - b[0])
  const out: Array<{ t: string; kept?: boolean }> = []
  let at = 0
  for (const [a, b] of spans) {
    if (a < at) continue
    if (a > at) out.push({ t: text.slice(at, a) })
    out.push({ t: text.slice(a, b), kept: true })
    at = b
  }
  if (at < text.length) out.push({ t: text.slice(at) })
  return out
}

// How a slot shows -----------------------------------------------------------------------------

/** One word for how a slot stands, for its mark in the text and its row: `varying` (drawn from
    its whole pool), `restricted` (limited to some variants or seeds), `words` (it goes in as its
    words: the server couldn't vary it), `writing` (its first variants are being written). */
export type SlotLookKind = 'varying' | 'writing' | 'restricted' | 'words'

export function lookOf(slot: Pick<ProgramSlot, 'state'> | null | undefined, s: ChoiceState | null | undefined,
                       pool?: ChoicePool | null): SlotLookKind {
  if (s?.off) return 'words'
  if (s?.values?.length || hasSeeds(s)) return 'restricted'
  const state = pool?.state || slot?.state
  if (!slot || slot.state === 'reading' || state === 'writing' || state === 'reading') return 'writing'
  if (state === 'as_written' || slot.state === 'as_written') return 'words'
  return 'varying'
}

/** The slot goes in as its words because its reading or its variants failed, not because of
    anything the user chose: it can be tried again. */
export function slotFailed(slot: Pick<ProgramSlot, 'state'> | null | undefined, s: ChoiceState | null | undefined,
                           pool?: ChoicePool | null): boolean {
  return !!slot && !s?.off && lookOf(slot, s, pool) === 'words'
}

/** "trans woman" as a row says it. */
export const cap = (s: string) => s.charAt(0).toUpperCase() + s.slice(1)

/** A person's picks as items for a row: Age (its stages, then single years), Gender, Descent
    (regions, then heritages). */
export function ageItems(s: ChoiceState | null | undefined, age: AgePicker | null | undefined): string[] {
  if (age?.legacy_stages || s?.seeds?.age?.values?.some(id => /^\d/.test(id))) {
    const years = pickedYears(s?.seeds, age)
    const runs: string[] = []
    for (let i = 0; i < years.length; i++) {
      const lo = years[i]
      while (i + 1 < years.length && years[i + 1] === years[i] + 1) i++
      runs.push(lo === years[i] ? String(lo) : `${lo}–${years[i]}`)
    }
    return runs
  }
  const stages = (s?.seeds?.age?.values || []).map(id => age?.stages.find(st => st.id === id)?.label || cap(id))
  return [...stages, ...[...(s?.seeds?.age?.years || [])].sort((a, b) => a - b).map(String)]
}
export const genderItems = (s: ChoiceState | null | undefined) => (s?.seeds?.gender?.values || []).map(cap)
export const descentItems = (s: ChoiceState | null | undefined) => [...(s?.seeds?.descent?.groups?.region || []), ...(s?.seeds?.descent?.values || [])]

/** Items read as one line: the first one or two in full, then "+27"; "years old" after single
    years alone. */
export function lineOf(items: string[], room = 34): { shown: string; more: number } {
  let f: { shown: string; more: number }
  if (items.length <= 2 && items.join(', ').length <= room * 1.6) f = { shown: items.join(', '), more: 0 }
  else {
    const k = items.length > 1 && items[0].length + items[1].length <= room ? 2 : 1
    f = { shown: items.slice(0, k).join(', '), more: items.length - k }
  }
  return items.length && items.every(i => /^\d+$/.test(i)) ? { ...f, shown: `${f.shown} years old` } : f
}
export const lineString = (items: string[]) => { const f = lineOf(items); return f.shown + (f.more ? ` +${f.more}` : '') }

export type RowValue =
  | { kind: 'writing' }
  /** `more`: more options are being written. */
  | { kind: 'varying'; text: string; more?: boolean }
  /** `failed`: the slot couldn't be varied (slotFailed), not the user's choice. */
  | { kind: 'words'; text: string; failed?: boolean }
  | { kind: 'restricted'; lines: Array<{ shown: string; more: number }> }

/** What a slot's row says: how many options its pool holds while it varies freely (with a
    quiet spinner while more are written), what it's limited to (a person: a line each for age, gender,
    descent, then variants), its words in quotes when it can't vary, or a shimmer while its
    first variants are written. A list of the user's own counts its options. */
export function rowValue(slot: Pick<ProgramSlot, 'state' | 'words'> | null, s: ChoiceState | null | undefined,
                         pool: ChoicePool | null | undefined, options: string[] = []): RowValue {
  const kind = slot ? lookOf(slot, s, pool) : (s?.values?.length ? 'restricted' : 'varying')
  if (kind === 'words') return { kind, text: `\u201c${slot?.words || ''}\u201d`, ...(slotFailed(slot, s, pool) ? { failed: true } : {}) }
  if (kind === 'writing') return { kind }
  if (kind === 'restricted') {
    const person = pool?.person
    const lines = person
      ? [ageItems(s, person.age), genderItems(s), descentItems(s), s?.values || []]
      : [s?.values || []]
    return { kind, lines: lines.filter(l => l.length).map(l => lineOf(l)) }
  }
  const n = pool?.variants?.length ?? (pool?.options?.length || options.length)
  return { kind: 'varying', text: `${n} option${n === 1 ? '' : 's'}`, ...(pool?.more ? { more: true } : {}) }
}

/** How many of a choice's options are in play: `of` the pool's `total` when it's limited to
    some (the picks, or the variants a person's seeds match), null while it draws from all. */
export function inPlayCount(pool: ChoicePool | null | undefined, s: ChoiceState | null | undefined,
                            total: number): { of: number; total: number } | null {
  if (s?.values?.length) return { of: s.values.length, total }
  if (!hasSeeds(s)) return null
  const of = (pool?.variants || []).filter(v => !v.own && variantMatches(v, s?.seeds, pool?.person)).length
  return { of, total }
}

/** The choice of the `n`-th list of the user's own in the text (1-based, as `findLists` counts
    them), given the options found there: the list choice in the same place with the same
    options, else the one list with those options. Null while the program doesn't have it
    (just typed, or edited since it was prepared). */
export function listChoiceAt(found: Array<{ items: string[] }>, choices: ProgramChoice[], n: number): ProgramChoice | null {
  const at = found[n - 1]
  if (!at) return null
  const lists = choices.filter(c => c.source === 'list' && !c.slot)
  const key = JSON.stringify(at.items.map(x => x.trim()))
  const same = (c: ProgramChoice) => JSON.stringify((c.options || []).map(x => x.trim())) === key
  if (lists[n - 1] && same(lists[n - 1])) return lists[n - 1]
  const match = lists.filter(same)
  return match.length === 1 ? match[0] : null
}

// Programs across edits ------------------------------------------------------------------------

/** Slots whose labels repeat, numbered in order ("Friend 1", "Friend 2"); the rest as they are. */
export function numberRepeats(slots: ProgramSlot[]): ProgramSlot[] {
  const count = new Map<string, number>()
  for (const s of slots) count.set(s.label, (count.get(s.label) || 0) + 1)
  const seen = new Map<string, number>()
  return slots.map((s) => {
    if ((count.get(s.label) || 0) < 2) return s
    const k = (seen.get(s.label) || 0) + 1
    seen.set(s.label, k)
    return { ...s, label: `${s.label} ${k}` }
  })
}

/** The pools of the choices a newly prepared program still has (an edit kept their slots): they
    show until the program's own pools arrive. */
export function keptPools(pools: Record<string, ChoicePool>, have: Record<string, unknown>): Record<string, ChoicePool> {
  return Object.fromEntries(Object.entries(pools).filter(([id]) => id in have))
}

type Shown = Pick<PreparedProgram, 'key' | 'slots' | 'choices'>
type Landed = Pick<PreparedProgram, 'slots' | 'choices' | 'from'>

/** For a program prepared after an edit: each choice id of the program shown before it, mapped
    to the id the same choice has now, by the parts the server matched (`was`: where each part
    stands in the text, not its id; two `<mug>`s with the first removed leave `mug`, which was
    `mug_2`). Null when the answer doesn't say (it wasn't matched against `prev`). */
export function carriedIds(prev: Shown | null | undefined, next: Landed): Record<string, string> | null {
  if (!prev?.key || !next.from || next.from !== prev.key) return null
  const before = new Set((prev.slots || []).map(s => s.id))
  const have = new Set((next.choices || []).map(c => c.id))
  const out: Record<string, string> = {}
  for (const s of next.slots || []) if (s.was && before.has(s.was) && have.has(s.id)) out[s.was] = s.id
  for (const c of next.choices || []) if (c.source === 'list' && c.was) out[c.was] = c.id
  return out
}

/** For a program prepared after an edit: each slot of the program shown before it whose words
    were edited in place (<man> to <fit man>), mapped to its id now. Empty when the answer
    wasn't matched against `prev`. Kept apart from carriedIds: what follows such a slot is only
    what keptThroughEdit keeps. */
export function editedIds(prev: Shown | null | undefined, next: Landed): Record<string, string> {
  if (!prev?.key || !next.from || next.from !== prev.key) return {}
  const before = new Set((prev.slots || []).map(s => s.id))
  const have = new Set((next.choices || []).map(c => c.id))
  const out: Record<string, string> = {}
  for (const s of next.slots || []) if (s.edited && !s.was && before.has(s.edited) && have.has(s.id)) out[s.edited] = s.id
  return out
}

/** What a slot's choice keeps when its words are edited: a person's age, gender and descent.
    Pinned variants and the user's own were for the old words, and go; so does the way it
    varies, which the new words are read for afresh. */
export function keptThroughEdit(s: ChoiceState | null | undefined): ChoiceState | null {
  return s?.seeds && !s.off ? cleanState({ seeds: s.seeds }) : null
}

/** Where an answer for slot `id` of the program `start` belongs now: the same id while the
    program is still `start`, else the id that slot has in the program prepared after the edit
    (carriedIds), or null when that slot is gone or the program moved on further (the answer is
    dropped, never shown on another slot: two `<mug>`s with the first removed leave `mug`, which
    must not get the removed one's variants). */
export function followId(id: string, start: Shown | null | undefined,
                         now: (Landed & Pick<PreparedProgram, 'key'>) | null | undefined): string | null {
  if (!start?.key || !now?.key) return null
  if (now.key === start.key) return id
  const ids = carriedIds(start, now)
  return ids && id in ids ? ids[id] : null
}

/** Values kept per choice id (what was chosen, the variants shown), moved to the ids a newly
    prepared program gives the same choices. With no map, by id: those the program still has. */
export function carryChoices<T>(byId: Record<string, T>, ids: Record<string, string> | null,
  prev: Shown | null | undefined, next: Pick<PreparedProgram, 'choices'>): Record<string, T> {
  const have = new Set((next.choices || []).map(c => c.id))
  if (!ids) return Object.fromEntries(Object.entries(byId).filter(([id]) => have.has(id)))
  const shown = new Set((prev?.choices || []).map(c => c.id))
  const out: Record<string, T> = {}
  for (const [id, v] of Object.entries(byId)) if (id in ids) out[ids[id]] = v
  for (const [id, v] of Object.entries(byId)) {
    if (id in ids || shown.has(id) || !have.has(id) || id in out) continue
    out[id] = v   // not the shown program's (kept from before it): by id
  }
  return out
}
