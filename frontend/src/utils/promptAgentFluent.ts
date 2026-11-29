/**
 * ToolView prompt-agent helpers for Fluent slots, choices, and prompting controls.
 *
 * Pure serialization of `state_context.prompt_options` / `state_context.prompt_choices`
 * and execution of `set_prompting`, `set_choice`, `set_slot`, and `remove_slot_variant`
 * against the same `usePromptProgram` API the UI uses, so the agent has parity with
 * `FluentSlotPicker`, `FluentSlotWay`, and the prompt menu — and every branch tests
 * without a DOM.
 */

import {
  ageItems, clearSeed, descentItems, hasSeeds, lineString, lookOf, pickedYears, setAgeRange,
  shownVariants, toggleGender, toggleHeritage, toggleRegion,
} from './programChoices.ts'
import type {
  AgePicker, ChoicePool, ChoiceState, ProgramChoice, ProgramChoices, ProgramSlot, SlotKind, SlotMode,
} from './programWire.ts'

export const DEFAULT_PROMPT_VARIETY = 0.55

export function clampVariety(value: number): number {
  return Math.round(Math.min(1, Math.max(0, value)) * 100) / 100
}

export interface PromptProgramAgentAdapter {
  status: { value: string }
  choices: { value: ProgramChoice[] }
  slotById: { value: Record<string, ProgramSlot> }
  states: { value: ProgramChoices }
  poolOf: (c: ProgramChoice | string) => ChoicePool | null
  optionsOf: (c: ProgramChoice) => string[]
  modeOf: (id: string) => SlotMode
  setMode: (id: string, mode: SlotMode) => void
  clearMode: (id: string) => void
  setState: (id: string, s: ChoiceState | null) => void
  setValues: (id: string, values: string[]) => void
  removeVariant: (id: string, text: string) => Promise<void>
}

export interface SerializePromptOptionsInput {
  rawMode: boolean
  directMode: boolean
  promptBrand: string
  llmUnconfigured: boolean
  detailName: string
  variety?: number
}

export interface AgentPromptOptions {
  mode: 'vary' | 'direct' | 'raw'
  mode_names: { vary: string; direct: string; raw: string }
  note?: string
  detail: string
  variety?: number
}

export function serializePromptOptions(input: SerializePromptOptionsInput): AgentPromptOptions {
  const mode: 'vary' | 'direct' | 'raw' = input.rawMode ? 'raw' : input.directMode ? 'direct' : 'vary'
  const parsedVariety = typeof input.variety === 'number' && Number.isFinite(input.variety)
    ? clampVariety(input.variety)
    : undefined
  return {
    mode,
    mode_names: { vary: input.promptBrand, direct: 'Direct', raw: 'Raw' },
    ...(input.llmUnconfigured && !input.rawMode ? { note: 'No chat model is set up, so every run is direct.' } : {}),
    detail: input.detailName,
    ...(mode === 'vary'
      ? { variety: parsedVariety ?? DEFAULT_PROMPT_VARIETY }
      : parsedVariety !== undefined
        ? { variety: parsedVariety }
        : {}),
  }
}

export interface AgentSlotSeeds {
  gender?: string[]
  age?: string
  descent?: string[]
}

export interface AgentAvailablePersonFilters {
  gender?: string[]
  age?: string
  descent_regions?: string[]
}

export interface AgentPromptChoice {
  id: string
  label: string
  type: 'slot' | 'list'
  words?: string
  kind?: SlotKind
  mode?: SlotMode | 'as_written'
  writing?: boolean
  seeds?: AgentSlotSeeds
  available_filters?: AgentAvailablePersonFilters
  options: string[]
  total_options: number
  limited_to?: string[]
  removed_count?: number
}

function allowedStages(age: AgePicker | undefined) {
  if (!age?.stages?.length) return []
  const ok = new Set(age.options || [])
  return age.stages.filter(st => !ok.size || ok.has(st.id))
}

function ageBounds(age: AgePicker | undefined): { min: number; max: number; top: number; open: boolean; topLabel: string; years: number[] } | null {
  const stages = allowedStages(age)
  const years = [...new Set(stages.flatMap(st => st.years))].sort((a, b) => a - b)
  if (!years.length) return null
  const min = years[0]
  const max = years[years.length - 1]
  const open = stages.some(st => st.id === '80+') && max > 80
  const top = open ? 80 : max
  return { min, max, top, open, topLabel: open ? `${top}+` : String(top), years }
}

function allowedRegions(pool: ChoicePool | null): Array<{ id: string; values: string[] }> {
  const d = pool?.person?.descent
  if (!d?.parts?.length) return []
  const fits = d.fits?.length ? new Set(d.fits) : null
  return d.parts
    .map(p => ({ id: p.id, values: fits ? p.values.filter(v => fits.has(v)) : p.values }))
    .filter(p => p.values.length > 0)
}

function allowedGenders(pool: ChoicePool | null): string[] {
  const g = pool?.person?.gender
  if (!g) return []
  return g.fits?.length ? g.fits : g.options || []
}

function serializeAvailableFilters(pool: ChoicePool | null): AgentAvailablePersonFilters | undefined {
  if (!pool?.person) return undefined
  const genders = allowedGenders(pool)
  const bounds = ageBounds(pool.person.age)
  const regions = allowedRegions(pool).map(r => r.id)
  const out: AgentAvailablePersonFilters = {}
  if (genders.length) out.gender = genders
  if (bounds) out.age = `${bounds.min}-${bounds.topLabel}`
  if (regions.length) out.descent_regions = regions
  return Object.keys(out).length ? out : undefined
}

function formatAgeSeeds(state: ChoiceState | null, age: AgePicker | undefined): string {
  const years = pickedYears(state?.seeds, age)
  if (!years.length) return lineString(ageItems(state, age))
  const bounds = ageBounds(age)
  const runs: string[] = []
  for (let i = 0; i < years.length; i++) {
    const lo = years[i]
    while (i + 1 < years.length && years[i + 1] === years[i] + 1) i++
    const hi = years[i]
    if (lo === hi) runs.push(bounds?.open && hi === bounds.max ? `${lo}+` : String(lo))
    else if (bounds?.open && hi === bounds.max) runs.push(`${lo}+`)
    else runs.push(`${lo}–${hi}`)
  }
  return runs.join(', ')
}

export function serializePromptChoices(program: PromptProgramAgentAdapter): AgentPromptChoice[] | undefined {
  if (program.status.value !== 'ready' || !program.choices.value.length) return undefined
  return program.choices.value.map((c) => {
    const slot = program.slotById.value[c.id] || null
    const state = program.states.value[c.id] || null
    const pool = program.poolOf(c)
    const allOptions = program.optionsOf(c)
    const previewOptions = slot && hasSeeds(state) ? shownVariants(pool, state).map(v => v.text) : allOptions

    const entry: AgentPromptChoice = {
      id: c.id,
      label: slot?.label || c.label,
      type: slot ? 'slot' : 'list',
      options: previewOptions.slice(0, 12),
      total_options: allOptions.length,
    }

    if (slot) {
      entry.words = slot.words
      entry.kind = slot.kind
      const look = lookOf(slot, state, pool)
      entry.mode = look === 'words' ? 'as_written' : program.modeOf(c.id)
      if (look === 'writing') entry.writing = true

      if (hasSeeds(state)) {
        const seeds: AgentSlotSeeds = {}
        if (state?.seeds?.gender?.values?.length) seeds.gender = [...state.seeds.gender.values]
        const ageText = formatAgeSeeds(state, pool?.person?.age)
        if (ageText) seeds.age = ageText
        const desc = descentItems(state)
        if (desc.length) seeds.descent = desc
        if (Object.keys(seeds).length) entry.seeds = seeds
      }

      if (slot.kind === 'person') {
        const avail = serializeAvailableFilters(pool)
        if (avail) entry.available_filters = avail
      }

      if (typeof pool?.removed_count === 'number' && pool.removed_count > 0) {
        entry.removed_count = pool.removed_count
      }
    }

    if (state?.values?.length) {
      entry.limited_to = [...state.values]
    }

    return entry
  })
}

// --- Command helpers --------------------------------------------------------

type OptionMatch =
  | { ok: true; value: string }
  | { ok: false; reason: 'missing' }
  | { ok: false; reason: 'ambiguous'; matches: string[] }

function matchOption(query: string, options: string[], allowSubstring: boolean): OptionMatch {
  const exact = options.find(o => o === query)
  if (exact !== undefined) return { ok: true, value: exact }
  const q = query.trim().toLowerCase()
  if (!q) return { ok: false, reason: 'missing' }
  const ci = options.find(o => o.toLowerCase() === q)
  if (ci !== undefined) return { ok: true, value: ci }
  if (allowSubstring) {
    const hits = options.filter(o => o.toLowerCase().includes(q))
    if (hits.length === 1) return { ok: true, value: hits[0] }
    if (hits.length > 1) return { ok: false, reason: 'ambiguous', matches: hits }
  }
  return { ok: false, reason: 'missing' }
}

function findChoice(program: PromptProgramAgentAdapter, rawKey: unknown): { choice: ProgramChoice; slot: ProgramSlot | null; label: string } | null {
  const key = String(rawKey ?? '').trim().toLowerCase()
  if (!key) return null
  const visible = program.choices.value
  const match = visible.find(c => c.id.toLowerCase() === key)
    || visible.find(c => (program.slotById.value[c.id]?.label || c.label || '').toLowerCase() === key)
    || visible.find(c => (c.label || '').toLowerCase() === key)
  if (!match) return null
  const slot = program.slotById.value[match.id] || null
  return { choice: match, slot, label: slot?.label || match.label }
}

export interface SetPromptingHost {
  promptBrand: string
  detailNames: Record<string, string>
  setMode: (way: 'fluent' | 'direct' | 'raw') => void
  setDetail: (level: string) => void
  setVariety: (value: number) => void
}

export function runSetPrompting(args: Record<string, any>, host: SetPromptingHost): string {
  const said: string[] = []
  if (args.mode != null) {
    const way = ({ vary: 'fluent', direct: 'direct', raw: 'raw' } as Record<string, 'fluent' | 'direct' | 'raw'>)[String(args.mode)]
    if (!way) return `Unknown mode "${args.mode}". Use vary, direct or raw.`
    host.setMode(way)
    said.push(`${way === 'fluent' ? host.promptBrand : way === 'raw' ? 'Raw' : 'Direct'}`)
  }
  if (args.detail != null) {
    const level = (Object.entries(host.detailNames).find(([, name]) => name === String(args.detail)) || [])[0]
    if (!level) return `Unknown detail "${args.detail}". Use off, medium or high.`
    host.setDetail(level)
    said.push(`detail ${args.detail}`)
  }
  if (args.variety != null) {
    const raw = args.variety
    const n = typeof raw === 'boolean' || (typeof raw === 'string' && !raw.trim()) ? NaN : Number(raw)
    if (!Number.isFinite(n)) return `Invalid variety "${raw}". Pass a number from 0.0 to 1.0.`
    const clamped = clampVariety(n)
    host.setVariety(clamped)
    said.push(`variety ${clamped}`)
  }
  return said.length ? said.join(', ') : 'Pass mode, detail, variety, or a combination.'
}

export function runSetChoice(args: Record<string, any>, program: PromptProgramAgentAdapter): string {
  const visible = program.choices.value
  if (program.status.value !== 'ready' || !visible.length) {
    return 'The prompt has no choices right now: it has none, or it is still being read.'
  }
  const found = findChoice(program, args.choice)
  if (!found) {
    return `"${args.choice}" isn't a choice in this prompt. Its choices are: ${visible.map(x => x.id).join(', ')}.`
  }
  const { choice: c, slot, label } = found
  const wanted = (Array.isArray(args.values) ? args.values : args.values != null ? [args.values] : [])
    .map((v: unknown) => String(v))
    .filter(v => v.trim().length > 0)
  const opts = program.optionsOf(c)

  const resolved = new Set<string>()
  for (const w of wanted) {
    const m = matchOption(w, opts, !!slot)
    if (m.ok) {
      resolved.add(m.value)
      continue
    }
    if (m.reason === 'ambiguous') {
      const preview = m.matches.slice(0, 5).map(x => `"${x}"`).join(', ')
      return `"${w}" matches multiple ${label} options (${preview}). Pass a more specific substring or exact option text.`
    }
    const hint = slot
      ? 'To steer this slot, edit its <words> in the prompt or use set_slot.'
      : 'To offer it, edit the {a|b} list in the prompt.'
    return `"${w}" isn't one of ${label}'s options: ${opts.slice(0, 12).join(' | ')}. ${hint}`
  }

  const ordered = opts.filter(o => resolved.has(o))
  program.setValues(c.id, ordered)
  return !ordered.length ? `${label} varies freely` : ordered.length === 1 ? `pinned ${label}` : `limited ${label}`
}

const GENDER_SYNONYMS: Record<string, string> = {
  women: 'woman',
  female: 'woman',
  females: 'woman',
  men: 'man',
  male: 'man',
  males: 'man',
  'non-binary': 'non-binary person',
  nonbinary: 'non-binary person',
  nb: 'non-binary person',
  'transgender woman': 'trans woman',
  'trans women': 'trans woman',
  'transgender man': 'trans man',
  'trans men': 'trans man',
}

function parseAgeSpec(raw: string, age: AgePicker | undefined): { lo: number; hi: number } | null {
  const s = raw.trim()
  if (!s) return null
  const bounds = ageBounds(age)
  if (!bounds) return null
  const norm = s.toLowerCase().replace(/[–—]/g, '-')

  // Exact stage id or label match (e.g. "30-34", "young adult", "80+").
  const stage = allowedStages(age).find(st =>
    st.id.toLowerCase().replace(/[–—]/g, '-') === norm
    || st.label.toLowerCase().replace(/[–—]/g, '-') === norm,
  )
  if (stage?.years?.length) {
    return { lo: Math.min(...stage.years), hi: Math.max(...stage.years) }
  }

  // Decade shorthand: "20s", "30s", "40s"...
  const decade = /^(\d{2})s$/.exec(norm)
  if (decade) {
    const start = Number(decade[1])
    return { lo: start, hi: Math.min(start + 9, bounds.max) }
  }

  // Open upper bound: "65+", "80+"
  const plus = /^(\d+)\+$/.exec(norm)
  if (plus) {
    return { lo: Number(plus[1]), hi: bounds.max }
  }

  // Range: "30-39", "25 to 34"
  const range = /^(\d+)\s*(?:-|to)\s*(\d+)$/.exec(norm)
  if (range) {
    return { lo: Number(range[1]), hi: Number(range[2]) }
  }

  // Single age: "32"
  const single = /^(\d+)$/.exec(norm)
  if (single) {
    const y = Number(single[1])
    return { lo: y, hi: y }
  }

  return null
}

function normalizeStringList(raw: unknown): string[] {
  if (raw == null) return []
  const items = Array.isArray(raw) ? raw : [raw]
  return items.map(x => String(x).trim()).filter(Boolean)
}

export function runSetSlot(args: Record<string, any>, program: PromptProgramAgentAdapter): string {
  const visible = program.choices.value
  if (program.status.value !== 'ready' || !visible.length) {
    return 'The prompt has no slots right now: it has none, or it is still being read.'
  }
  const found = findChoice(program, args.slot)
  if (!found) {
    const slots = visible.filter(c => !!program.slotById.value[c.id])
    const list = slots.length ? slots.map(c => c.id).join(', ') : 'none'
    return `"${args.slot}" isn't a slot in this prompt. Its slots are: ${list}.`
  }
  const { choice: c, slot, label } = found
  if (!slot) {
    return `"${label}" is a {a|b} list, not a slot. Use set_choice to pick its options, or edit the list in the prompt.`
  }

  const hasMode = 'mode' in args && args.mode !== undefined && args.mode !== null
  const hasGender = 'gender' in args && args.gender !== undefined
  const hasAge = 'age' in args && args.age !== undefined
  const hasDescent = 'descent' in args && args.descent !== undefined
  if (!hasMode && !hasGender && !hasAge && !hasDescent) {
    return 'Pass mode, gender, age, descent, or a combination.'
  }

  const changes: string[] = []

  // Validate mode first before mutating anything.
  let targetMode: SlotMode | null = null
  if (hasMode) {
    const rawMode = String(args.mode).trim().toLowerCase()
    if (rawMode === 'one' || rawMode === 'detail') targetMode = 'one'
    else if (rawMode === 'kind' || rawMode === 'variety') targetMode = 'kind'
    else if (rawMode === 'as_written') {
      return `Slots do not have an as_written mode. To keep "${slot.words}" literal with no variation, remove the <...> brackets from the prompt with edit_prompt.`
    } else {
      return `Unknown slot mode "${args.mode}". Use 'one' (Add Detail) or 'kind' (Add Variety).`
    }
  }

  const wantsFilters = hasGender || hasAge || hasDescent
  const pool = program.poolOf(c)

  if (wantsFilters) {
    if (slot.kind !== 'person') {
      return `"${label}" is a ${slot.kind} slot, not a person slot — gender, age, and descent filters only apply to person slots.`
    }
    if (targetMode === 'one' || (!targetMode && program.modeOf(c.id) === 'one')) {
      return `"${label}" is in 'one' (Add Detail) mode, which has no person filters. Switch mode to 'kind' or edit the slot's <words> in the prompt.`
    }
    if (!pool?.person) {
      return `"${label}" doesn't have person filters loaded yet.`
    }
  }

  // Validate filters completely before applying any state writes.
  let nextState: ChoiceState | null = program.states.value[c.id] || null
  if (targetMode) {
    // Switching mode clears old picks/seeds cleanly.
    const currentMode = program.modeOf(c.id)
    if (currentMode !== targetMode) {
      nextState = null
    }
  }

  if (wantsFilters && pool?.person) {
    if (hasGender) {
      const avail = allowedGenders(pool)
      if (!pool.person.gender || !avail.length) {
        return `"${label}" does not have a gender filter.`
      }
      const list = normalizeStringList(args.gender)
      if (!list.length) {
        nextState = clearSeed(nextState, 'gender', pool)
        changes.push('gender: Any')
      } else {
        const matched: string[] = []
        for (const item of list) {
          const lower = item.toLowerCase()
          const canonical = GENDER_SYNONYMS[lower] || lower
          const hit = avail.find(g => g.toLowerCase() === lower) || avail.find(g => g.toLowerCase() === canonical)
          if (!hit) {
            return `"${item}" isn't available for ${label}'s gender filter (allowed: ${avail.join(', ')}). Edit the slot's <words> in the prompt to change it.`
          }
          if (!matched.includes(hit)) matched.push(hit)
        }
        nextState = clearSeed(nextState, 'gender', pool)
        for (const g of matched) nextState = toggleGender(nextState, g, pool)
        changes.push(`gender: ${matched.join(', ')}`)
      }
    }

    if (hasAge) {
      const bounds = ageBounds(pool.person.age)
      if (!pool.person.age || !bounds) {
        return `"${label}" does not have an age filter.`
      }
      const rawAge = args.age === null ? '' : String(args.age).trim()
      if (!rawAge || rawAge.toLowerCase() === 'any') {
        nextState = clearSeed(nextState, 'age', pool)
        changes.push('age: Any')
      } else {
        const parsed = parseAgeSpec(rawAge, pool.person.age)
        const updated = parsed ? setAgeRange(nextState, parsed.lo, parsed.hi, pool) : undefined
        if (updated === undefined) {
          return `Age "${rawAge}" is outside ${label}'s allowed range (${bounds.min}–${bounds.topLabel}).`
        }
        nextState = updated
        const ageLabel = parsed!.lo === parsed!.hi
          ? String(parsed!.lo)
          : bounds.open && parsed!.hi === bounds.max
            ? `${parsed!.lo}+`
            : `${parsed!.lo}–${parsed!.hi}`
        changes.push(`age: ${ageLabel}`)
      }
    }

    if (hasDescent) {
      const regions = allowedRegions(pool)
      if (!pool.person.descent || !regions.length) {
        return `"${label}" does not have a descent filter.`
      }
      const list = normalizeStringList(args.descent)
      if (!list.length) {
        nextState = clearSeed(nextState, 'descent', pool)
        changes.push('descent: Any')
      } else {
        const pickedRegions: string[] = []
        const pickedHeritages: string[] = []
        for (const item of list) {
          const lower = item.toLowerCase()
          const reg = regions.find(r => r.id.toLowerCase() === lower)
          if (reg) {
            if (!pickedRegions.includes(reg.id)) pickedRegions.push(reg.id)
            continue
          }
          let heritage: string | null = null
          for (const r of regions) {
            const h = r.values.find(v => v.toLowerCase() === lower)
            if (h) { heritage = h; break }
          }
          if (heritage) {
            if (!pickedHeritages.includes(heritage)) pickedHeritages.push(heritage)
            continue
          }
          return `"${item}" isn't a valid descent region or heritage for ${label}. Available regions: ${regions.map(r => r.id).join(', ')}.`
        }
        nextState = clearSeed(nextState, 'descent', pool)
        for (const r of pickedRegions) nextState = toggleRegion(nextState, r, pool)
        for (const h of pickedHeritages) {
          if (!nextState?.seeds?.descent?.groups?.region?.some(rId =>
            regions.find(r => r.id === rId)?.values.includes(h),
          )) {
            nextState = toggleHeritage(nextState, h, pool, true)
          }
        }
        changes.push(`descent: ${[...pickedRegions, ...pickedHeritages].join(', ')}`)
      }
    }
  }

  // Apply mutations now that all inputs validated cleanly.
  if (targetMode) {
    const existing = program.states.value[c.id]
    if (targetMode === 'one') {
      if (slot.one && existing?.mode === 'kind') program.clearMode(c.id)
      else program.setMode(c.id, 'one')
    } else {
      if (!slot.one && existing?.mode === 'one') program.clearMode(c.id)
      else program.setMode(c.id, 'kind')
    }
    changes.unshift(`mode: ${targetMode}`)
  }

  if (wantsFilters) {
    const storedMode = program.states.value[c.id]?.mode
    const finalState = storedMode && !nextState?.mode ? { ...(nextState || {}), mode: storedMode } : nextState
    program.setState(c.id, finalState)
  }

  return `updated ${label} (${changes.join('; ')})`
}

export async function runRemoveSlotVariant(args: Record<string, any>, program: PromptProgramAgentAdapter): Promise<string> {
  const visible = program.choices.value
  if (program.status.value !== 'ready' || !visible.length) {
    return 'The prompt has no slots right now: it has none, or it is still being read.'
  }
  const found = findChoice(program, args.slot)
  if (!found) {
    const slots = visible.filter(c => !!program.slotById.value[c.id])
    const list = slots.length ? slots.map(c => c.id).join(', ') : 'none'
    return `"${args.slot}" isn't a slot in this prompt. Its slots are: ${list}.`
  }
  const { choice: c, slot, label } = found
  if (!slot) {
    return `"${label}" is a {a|b} list, not a slot — edit the list in the prompt to remove an option.`
  }

  const queries = normalizeStringList(args.variants)
  if (!queries.length) {
    return 'Pass one or more variants to remove.'
  }

  const opts = program.optionsOf(c)
  const resolved: string[] = []
  for (const q of queries) {
    const m = matchOption(q, opts, true)
    if (m.ok) {
      if (!resolved.includes(m.value)) resolved.push(m.value)
      continue
    }
    if (m.reason === 'ambiguous') {
      const preview = m.matches.slice(0, 5).map(x => `"${x}"`).join(', ')
      return `"${q}" matches multiple ${label} variants (${preview}). Pass a more specific substring or exact text so the wrong one isn't removed.`
    }
    return `"${q}" didn't match any variant in ${label}. Current options: ${opts.slice(0, 12).join(' | ')}.`
  }

  try {
    for (const text of resolved) {
      await program.removeVariant(c.id, text)
    }
  } catch (e: any) {
    return `Failed to remove variant from ${label}: ${e?.message || 'server error'}.`
  }

  return `removed ${resolved.length} variant${resolved.length === 1 ? '' : 's'} from ${label}`
}
