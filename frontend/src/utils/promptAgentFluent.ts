/**
 * ToolView prompt-agent helpers for Fluent slots, choices, and prompting controls.
 *
 * Pure serialization of `state_context.prompt_options` / `state_context.prompt_choices`
 * and execution of `set_prompting`, `set_choice`, `set_slot`, and `remove_slot_variant`
 * against the same `usePromptProgram` API the UI uses, so the agent has parity with
 * `FluentSlotPicker`, `FluentSlotWay`, and the prompt menu — and every branch tests
 * without a DOM.
 */

import { DEFAULT_VARIETY, clampVariety } from './fluentSubmit.ts'
import {
  ageItems, cleanState, descentItems, hasSeeds, lineString, lookOf, pickedYears, setAgeRange,
  shownVariants, slotWays, withSeeds,
} from './programChoices.ts'
import type {
  AgePicker, ChoicePool, ChoiceSeeds, ChoiceState, ProgramChoice, ProgramChoices, ProgramSlot, SlotKind, SlotMode,
} from './programWire.ts'

export interface PromptProgramAgentAdapter {
  program?: { value: { key: string | null } | null }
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
  const hasVariety = typeof input.variety === 'number' && Number.isFinite(input.variety)
  const parsedVariety = hasVariety ? clampVariety(input.variety) : undefined
  return {
    mode,
    mode_names: { vary: input.promptBrand, direct: 'Direct', raw: 'Raw' },
    ...(input.llmUnconfigured && !input.rawMode ? { note: 'No chat model is set up, so every run is direct.' } : {}),
    detail: input.detailName,
    ...(mode === 'vary'
      ? { variety: parsedVariety ?? DEFAULT_VARIETY }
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
  if (!pool?.person || pool.person_pending) return undefined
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

type ChoiceLookup =
  | { ok: true; choice: ProgramChoice; slot: ProgramSlot | null; label: string }
  | { ok: false; reason: 'missing' }
  | { ok: false; reason: 'ambiguous'; candidates: ProgramChoice[] }

function findChoice(program: PromptProgramAgentAdapter, rawKey: unknown): ChoiceLookup {
  const key = String(rawKey ?? '').trim().toLowerCase()
  if (!key) return { ok: false, reason: 'missing' }
  const visible = program.choices.value
  const exactId = visible.find(c => c.id.toLowerCase() === key)
  if (exactId) {
    const slot = program.slotById.value[exactId.id] || null
    return { ok: true, choice: exactId, slot, label: slot?.label || exactId.label }
  }
  const byLabel = visible.filter((c) => {
    const display = (program.slotById.value[c.id]?.label || c.label || '').toLowerCase()
    const raw = (c.label || '').toLowerCase()
    return display === key || raw === key
  })
  if (byLabel.length === 1) {
    const match = byLabel[0]
    const slot = program.slotById.value[match.id] || null
    return { ok: true, choice: match, slot, label: slot?.label || match.label }
  }
  if (byLabel.length > 1) return { ok: false, reason: 'ambiguous', candidates: byLabel }

  return { ok: false, reason: 'missing' }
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
  if (!found.ok) {
    if (found.reason === 'ambiguous') {
      return `"${args.choice}" matches multiple choices (${found.candidates.map(x => x.id).join(', ')}). Pass the exact choice id.`
    }
    return `"${args.choice}" isn't a choice in this prompt. Its choices are: ${visible.map(x => x.id).join(', ')}.`
  }
  const { choice: c, slot, label } = found
  const wanted = (Array.isArray(args.values) ? args.values : args.values != null ? [args.values] : [])
    .map((v: unknown) => String(v))
    .filter(v => v.trim().length > 0)
  const existing = program.states.value[c.id] || null
  const allOpts = program.optionsOf(c)
  const seedsActive = !!slot && hasSeeds(existing)
  // Resolve pins against the same filtered options the picker shows when person filters are active.
  const opts = seedsActive
    ? [...new Set([...(existing?.add || []), ...shownVariants(program.poolOf(c), existing).map(v => v.text)])]
    : allOpts

  const resolved = new Set<string>()
  for (const w of wanted) {
    // Check exact/CI matches in visible options first, then exact/CI matches in the full pool
    // before falling back to substring matching so a hidden exact option (e.g. "Alex") never
    // resolves by substring to a different visible option (e.g. "Alexandra").
    const exactShown = matchOption(w, opts, false)
    if (exactShown.ok) {
      resolved.add(exactShown.value)
      continue
    }
    if (seedsActive) {
      const exactHidden = matchOption(w, allOpts, false)
      if (exactHidden.ok) {
        const shown = opts.length ? opts.slice(0, 12).join(' | ') : 'none'
        return `"${w}" is hidden by ${label}'s active person filters. Adjust or clear the filters with set_slot first, or pick from the matching options: ${shown}.`
      }
    }
    const m = slot ? matchOption(w, opts, true) : exactShown
    if (m.ok) {
      resolved.add(m.value)
      continue
    }
    if (m.reason === 'ambiguous') {
      const preview = m.matches.slice(0, 5).map(x => `"${x}"`).join(', ')
      return `"${w}" matches multiple ${label} options (${preview}). Pass a more specific substring or exact option text.`
    }
    if (seedsActive) {
      const hidden = matchOption(w, allOpts, true)
      if (hidden.ok || hidden.reason === 'ambiguous') {
        const shown = opts.length ? opts.slice(0, 12).join(' | ') : 'none'
        return `"${w}" is hidden by ${label}'s active person filters. Adjust or clear the filters with set_slot first, or pick from the matching options: ${shown}.`
      }
    }
    const hint = slot
      ? 'To steer this slot, edit its <words> in the prompt or use set_slot.'
      : 'To offer it, edit the {a|b} list in the prompt.'
    return `"${w}" isn't one of ${label}'s options: ${opts.slice(0, 12).join(' | ')}. ${hint}`
  }

  const ordered = opts.filter(o => resolved.has(o))
  if (slot) {
    // Preserve active person filters (seeds), user-added variants, and slot mode — matching the picker.
    const base: ChoiceState = existing?.off
      ? { ...(existing.add?.length ? { add: existing.add } : {}), ...(existing.mode ? { mode: existing.mode } : {}) }
      : { ...(existing || {}) }
    delete base.from
    const next = cleanState({ ...base, values: ordered })
    program.setState(c.id, next)
    if (!ordered.length) return hasSeeds(next) ? `${label} unpinned (filters kept)` : `${label} varies freely`
    return ordered.length === 1 ? `pinned ${label}` : `limited ${label}`
  }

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

function formatAvailableFiltersSummary(avail: AgentAvailablePersonFilters | undefined): string | null {
  if (!avail) return null
  const parts: string[] = []
  if (avail.gender?.length) parts.push(`gender: ${avail.gender.join(', ')}`)
  if (avail.age) parts.push(`age: ${avail.age}`)
  if (avail.descent_regions?.length) parts.push(`descent_regions: ${avail.descent_regions.join(', ')}`)
  return parts.length ? `available filters (${parts.join('; ')})` : null
}

export interface SetSlotHost {
  slotKind?: (slot: { n: number; words: string }) => Promise<string | null>
  varySlot?: (slot: { n: number; words: string }, kind: string) => boolean
  /** Reload the prepared program and pools after a mode change or rewrite so the refreshed
      slot ID (e.g. `person_2`) and person filters are available within the same turn. */
  refreshSlot?: (target: {
    id: string
    n: number
    words: string
    rewritten: boolean
    waitForFilters: boolean
  }) => Promise<string | null>
}

export async function runSetSlot(
  args: Record<string, any>,
  program: PromptProgramAgentAdapter,
  host?: SetSlotHost,
): Promise<string> {
  const visible = program.choices.value
  if (program.status.value !== 'ready' || !visible.length) {
    return 'The prompt has no slots right now: it has none, or it is still being read.'
  }
  const found = findChoice(program, args.slot)
  if (!found.ok) {
    if (found.reason === 'ambiguous') {
      return `"${args.slot}" matches multiple slots (${found.candidates.map(x => x.id).join(', ')}). Pass the exact slot id.`
    }
    const slots = visible.filter(c => !!program.slotById.value[c.id])
    const list = slots.length ? slots.map(c => c.id).join(', ') : 'none'
    return `"${args.slot}" isn't a slot in this prompt. Its slots are: ${list}.`
  }
  if (!found.slot) {
    return `"${found.label}" is a {a|b} list, not a slot. Use set_choice to pick its options, or edit the list in the prompt.`
  }

  let activeChoice = found.choice
  let activeSlot = found.slot
  let activeLabel = found.label

  const hasMode = 'mode' in args && args.mode !== undefined && args.mode !== null
  const hasGender = 'gender' in args && args.gender !== undefined
  const hasAge = 'age' in args && args.age !== undefined
  const hasDescent = 'descent' in args && args.descent !== undefined
  if (!hasMode && !hasGender && !hasAge && !hasDescent) {
    return 'Pass mode, gender, age, descent, or a combination.'
  }

  // Validate mode first before mutating anything.
  let targetMode: SlotMode | null = null
  if (hasMode) {
    const rawMode = String(args.mode).trim().toLowerCase()
    if (rawMode === 'one' || rawMode === 'detail') targetMode = 'one'
    else if (rawMode === 'kind' || rawMode === 'variety') targetMode = 'kind'
    else if (rawMode === 'as_written') {
      return `Slots do not have an as_written mode. To keep "${activeSlot.words}" literal with no variation, remove the <...> brackets from the prompt with set_prompt.`
    } else {
      return `Unknown slot mode "${args.mode}". Use 'one' (Add Detail) or 'kind' (Add Variety).`
    }
  }

  const wantsFilters = hasGender || hasAge || hasDescent
  let activeState = program.states.value[activeChoice.id] || null

  // Match FluentSlotWay's exact action selection via slotWays().
  let modeAction: 'none' | 'clear' | 'kind' | 'rewrite' = 'none'
  let rewriteKind: string | null = null
  let modeNote: string | null = null
  if (targetMode) {
    const ways = slotWays(activeSlot, activeState)
    if (targetMode === 'one') {
      if (ways.detail === 'clear') {
        if (wantsFilters) {
          return `"${activeLabel}" in 'one' (Add Detail) mode has no person filters. Keep mode 'kind' to filter it.`
        }
        modeAction = 'clear'
      } else if (!wantsFilters) {
        return `"${activeLabel}" is already in Add Detail ('one') mode.`
      } else {
        modeNote = program.modeOf(activeChoice.id) === 'one'
          ? "already in Add Detail ('one') mode"
          : 'mode unchanged (already at reader default)'
      }
    } else {
      if (ways.way === 'any') {
        if (!wantsFilters) return `"${activeLabel}" is already in Add Variety ('kind') mode.`
        modeNote = "mode already 'kind'"
      } else if (ways.variety === 'kind') {
        modeAction = 'kind'
      } else {
        const expectedN = activeSlot.n
        const expectedWords = activeSlot.words
        const wider = (await host?.slotKind?.({ n: expectedN, words: expectedWords }))?.trim() || ''
        // Revalidate target after async slotKind lookup so we never mutate or report a stale slot.
        if (program.status.value !== 'ready') {
          return `"${activeLabel}" changed while looking up a wider variety mode; try again once the prompt finishes loading.`
        }
        const nowChoice = program.choices.value.find(x => x.id === activeChoice.id) || null
        const nowSlot = nowChoice ? program.slotById.value[nowChoice.id] || null : null
        if (!nowChoice || !nowSlot || nowSlot.n !== expectedN || nowSlot.words !== expectedWords) {
          return `"${activeLabel}" changed while looking up a wider variety mode; try again.`
        }
        activeChoice = nowChoice
        activeSlot = nowSlot
        activeLabel = nowSlot.label || nowChoice.label
        activeState = program.states.value[nowChoice.id] || null

        const resolved = slotWays(activeSlot, activeState, wider)
        if (resolved.way === 'any') {
          if (!wantsFilters) return `"${activeLabel}" is already in Add Variety ('kind') mode.`
          modeNote = "mode already 'kind'"
        } else if (resolved.variety === 'kind') {
          modeAction = 'kind'
        } else if (resolved.variety === 'rewrite' && wider && host?.varySlot) {
          modeAction = 'rewrite'
          rewriteKind = wider
        } else if (!wantsFilters) {
          return `"${activeLabel}" has no wider variety mode; edit its <words> in the prompt to broaden it.`
        } else {
          modeNote = 'no wider variety mode'
        }
      }
    }
  }

  let appliedPrefix: string | null = null
  let appliedIdNote: string | null = null

  if (modeAction === 'clear') {
    program.clearMode(activeChoice.id)
    return `updated ${activeLabel} (mode: one)`
  }

  if (modeAction === 'kind' || modeAction === 'rewrite') {
    if (modeAction === 'kind' && wantsFilters && activeSlot.state !== 'reading' && activeSlot.kind !== 'person') {
      return `"${activeLabel}" is a ${activeSlot.kind} slot, not a person slot — gender, age, and descent filters only apply to person slots.`
    }
    const prevId = activeChoice.id
    const prevN = activeSlot.n
    const expectedWords = modeAction === 'rewrite' ? rewriteKind! : activeSlot.words
    if (modeAction === 'kind') {
      program.setMode(activeChoice.id, 'kind')
    } else {
      const rewrote = host!.varySlot!({ n: prevN, words: activeSlot.words }, rewriteKind!)
      if (!rewrote) {
        return `Could not broaden "${activeLabel}" to <${rewriteKind}> because the slot could no longer be found in the editor.`
      }
    }

    const actionPrefix = modeAction === 'rewrite'
      ? `broadened ${activeLabel} to <${rewriteKind}>`
      : `switched ${activeLabel} to mode 'kind'`

    const refreshedId = host?.refreshSlot
      ? await host.refreshSlot({
        id: prevId,
        n: prevN,
        words: expectedWords,
        rewritten: modeAction === 'rewrite',
        waitForFilters: wantsFilters || activeSlot.kind === 'person',
      })
      : null
    const rawChoice = refreshedId && program.status.value === 'ready'
      ? program.choices.value.find(x => x.id === refreshedId) || null
      : null
    const rawSlot = rawChoice ? program.slotById.value[rawChoice.id] || null : null
    // Require exact ordinal + words match so a cancelled/undone refresh can never hit another slot.
    const matchesTarget = !!rawChoice && !!rawSlot
      && rawSlot.n === prevN
      && rawSlot.words === expectedWords
      && (modeAction === 'rewrite' || rawChoice.id === prevId)
    const refreshedChoice = matchesTarget ? rawChoice : null
    const refreshedSlot = matchesTarget ? rawSlot : null
    const refreshedPool = refreshedChoice ? program.poolOf(refreshedChoice) : null
    const idNote = refreshedChoice && refreshedChoice.id !== prevId ? `slot id: ${refreshedChoice.id}` : null
    const idSuffix = idNote ? ` (${idNote})` : ''

    if (!wantsFilters) {
      const parts: string[] = []
      if (idNote) parts.push(idNote)
      parts.push('mode: kind')
      if (refreshedSlot?.state === 'reading') {
        parts.push('still reading')
      } else if (refreshedSlot?.kind === 'person') {
        const summary = formatAvailableFiltersSummary(serializeAvailableFilters(refreshedPool))
        parts.push(summary || 'person filters still loading')
      }
      return `${actionPrefix} (${parts.join('; ')})`
    }

    if (!refreshedChoice || !refreshedSlot) {
      return modeAction === 'kind'
        ? `${actionPrefix}; the slot is still loading — call set_slot with slot="${prevId}" once ready to apply the filters.`
        : `${actionPrefix}; the reloaded slot isn't ready yet — wait for it to finish loading before applying filters.`
    }
    if (refreshedSlot.state === 'reading') {
      return `${actionPrefix}${idSuffix}; the slot is still being read — call set_slot with slot="${refreshedChoice.id}" once ready to apply the filters.`
    }
    if (refreshedSlot.kind !== 'person') {
      return `${actionPrefix}${idSuffix}, but "${refreshedSlot.label || refreshedChoice.label}" is a ${refreshedSlot.kind} slot — gender, age, and descent filters only apply to person slots.`
    }
    if (program.modeOf(refreshedChoice.id) === 'one') {
      return `${actionPrefix}${idSuffix}, but "${refreshedSlot.label || refreshedChoice.label}" is in 'one' (Add Detail) mode and has no person filters.`
    }
    if (!refreshedPool?.person || refreshedPool.person_pending) {
      return `${actionPrefix}${idSuffix}; person filters are still loading — call set_slot with slot="${refreshedChoice.id}" once ready to apply the filters.`
    }

    activeChoice = refreshedChoice
    activeSlot = refreshedSlot
    activeLabel = refreshedSlot.label || refreshedChoice.label
    activeState = program.states.value[refreshedChoice.id] || null
    appliedPrefix = actionPrefix
    appliedIdNote = idNote
  }

  const failFilter = (msg: string) => (appliedPrefix
    ? `${appliedPrefix}${appliedIdNote ? ` (${appliedIdNote})` : ''}, but ${msg}`
    : msg)

  // Filter-only, already in the requested mode with filters, or refreshed after a mode change.
  const pool = program.poolOf(activeChoice)
  if (wantsFilters) {
    if (activeSlot.state === 'reading') {
      return failFilter(`"${activeLabel}" is still being read — try again once it finishes loading.`)
    }
    if (activeSlot.kind !== 'person') {
      return failFilter(`"${activeLabel}" is a ${activeSlot.kind} slot, not a person slot — gender, age, and descent filters only apply to person slots.`)
    }
    if (program.modeOf(activeChoice.id) === 'one') {
      return failFilter(`"${activeLabel}" is in 'one' (Add Detail) mode, which has no person filters. Switch mode to 'kind' or edit the slot's <words> in the prompt.`)
    }
    if (!pool?.person || pool.person_pending) {
      return failFilter(`"${activeLabel}" doesn't have person filters loaded yet.`)
    }
  }

  // Build the complete target seeds first, then prune conflicting pins once via withSeeds().
  const changes: string[] = []
  const nextSeeds: ChoiceSeeds = { ...(activeState?.seeds || {}) }

  if (wantsFilters && pool?.person) {
    if (hasGender) {
      const avail = allowedGenders(pool)
      if (!pool.person.gender || !avail.length) {
        return failFilter(`"${activeLabel}" does not have a gender filter.`)
      }
      const list = normalizeStringList(args.gender)
      if (!list.length) {
        delete nextSeeds.gender
        changes.push('gender: Any')
      } else {
        const matched: string[] = []
        for (const item of list) {
          const lower = item.toLowerCase()
          const canonical = GENDER_SYNONYMS[lower] || lower
          const hit = avail.find(g => g.toLowerCase() === lower) || avail.find(g => g.toLowerCase() === canonical)
          if (!hit) {
            return failFilter(`"${item}" isn't available for ${activeLabel}'s gender filter (allowed: ${avail.join(', ')}). Edit the slot's <words> in the prompt to change it.`)
          }
          if (!matched.includes(hit)) matched.push(hit)
        }
        nextSeeds.gender = { values: matched }
        changes.push(`gender: ${matched.join(', ')}`)
      }
    }

    if (hasAge) {
      const bounds = ageBounds(pool.person.age)
      if (!pool.person.age || !bounds) {
        return failFilter(`"${activeLabel}" does not have an age filter.`)
      }
      const rawAge = args.age === null ? '' : String(args.age).trim()
      if (!rawAge || rawAge.toLowerCase() === 'any') {
        delete nextSeeds.age
        changes.push('age: Any')
      } else {
        const parsed = parseAgeSpec(rawAge, pool.person.age)
        const validated = parsed ? setAgeRange(null, parsed.lo, parsed.hi, pool) : undefined
        if (validated === undefined) {
          return failFilter(`Age "${rawAge}" is outside ${activeLabel}'s allowed range (${bounds.min}–${bounds.topLabel}).`)
        }
        if (validated?.seeds?.age) nextSeeds.age = validated.seeds.age
        else delete nextSeeds.age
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
        return failFilter(`"${activeLabel}" does not have a descent filter.`)
      }
      const list = normalizeStringList(args.descent)
      if (!list.length) {
        delete nextSeeds.descent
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
          return failFilter(`"${item}" isn't a valid descent region or heritage for ${activeLabel}. Available regions: ${regions.map(r => r.id).join(', ')}.`)
        }
        // Fold any region whose allowed heritages are all selected into pickedRegions (matching the picker).
        const remaining = new Set(pickedHeritages)
        for (const r of regions) {
          if (pickedRegions.includes(r.id)) {
            for (const h of r.values) remaining.delete(h)
          } else if (r.values.length && r.values.every(h => remaining.has(h))) {
            pickedRegions.push(r.id)
            for (const h of r.values) remaining.delete(h)
          }
        }
        const finalHeritages = pickedHeritages.filter(h => remaining.has(h))
        nextSeeds.descent = {
          ...(finalHeritages.length ? { values: finalHeritages } : {}),
          ...(pickedRegions.length ? { groups: { region: pickedRegions } } : {}),
        }
        changes.push(`descent: ${[...pickedRegions, ...finalHeritages].join(', ')}`)
      }
    }
  }

  const finalState = withSeeds(activeState, nextSeeds, pool)
  program.setState(activeChoice.id, finalState)
  if (appliedPrefix) {
    const parts = [...(appliedIdNote ? [appliedIdNote] : []), ...changes]
    return `${appliedPrefix} (${parts.join('; ')})`
  }
  const parts = [...(modeNote ? [modeNote] : []), ...changes]
  return `updated ${activeLabel} (${parts.join('; ')})`
}

export async function runRemoveSlotVariant(args: Record<string, any>, program: PromptProgramAgentAdapter): Promise<string> {
  const visible = program.choices.value
  if (program.status.value !== 'ready' || !visible.length) {
    return 'The prompt has no slots right now: it has none, or it is still being read.'
  }
  const found = findChoice(program, args.slot)
  if (!found.ok) {
    if (found.reason === 'ambiguous') {
      return `"${args.slot}" matches multiple slots (${found.candidates.map(x => x.id).join(', ')}). Pass the exact slot id so the wrong pool isn't modified.`
    }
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

  const expectedKey = program.program?.value?.key ?? null
  const expectedId = c.id
  const expectedN = slot.n
  const expectedWords = slot.words
  const targetUnchanged = () => {
    if (expectedKey !== null && program.program?.value?.key !== expectedKey) return false
    if (program.status.value !== 'ready') return false
    const nowChoice = program.choices.value.find(x => x.id === expectedId)
    const nowSlot = nowChoice ? program.slotById.value[expectedId] : null
    return !!nowChoice && !!nowSlot && nowSlot.n === expectedN && nowSlot.words === expectedWords
  }

  let removedCount = 0
  try {
    for (const text of resolved) {
      if (!targetUnchanged()) {
        if (removedCount > 0) {
          return `removed ${removedCount} of ${resolved.length} variants from ${label}, then stopped because the slot changed during removal.`
        }
        return `Stopped removing variants from ${label} because the slot changed.`
      }
      await program.removeVariant(expectedId, text)
      removedCount++
    }
  } catch (e: any) {
    return `Failed to remove variant from ${label}: ${e?.message || 'server error'}.`
  }

  return `removed ${removedCount} variant${removedCount === 1 ? '' : 's'} from ${label}`
}
