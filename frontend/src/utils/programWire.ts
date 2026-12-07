/**
 * Fluent's wire shapes, in one place: what /prompt-programs/prepare and /prompt-programs/pools
 * answer, and what the user's choices look like when stored and sent.
 *
 * A slot is words in angle brackets in the prompt (`<young woman>`). Its value is a variant of
 * those words, written by the chat model in the background and kept as the slot's pool; each
 * slot is one choice, with the slot's id. A `{a|b}` list in the prompt is a choice with no slot.
 */

export type SlotKind = 'person' | 'animal' | 'camera' | 'light' | 'list' | 'free'

/** How a slot stands: `reading` (not read yet), `writing` (read; its first variants are being
    written), `ready` (a pool to draw from), `as_written` (its reading or its writer gave
    nothing: it stands as its words until the next prepare tries again). */
export type SlotState = 'reading' | 'writing' | 'ready' | 'as_written'

/** How a slot varies: `kind` (a different one of its kind each time: Add Variety on a named
    thing) or `one` (the same one specific thing, shown different ways: Add Detail). */
export type SlotMode = 'one' | 'kind'

/** One slot of the prompt, as /prepare reads it. */
export interface ProgramSlot {
  id: string
  /** Its 1-based order in the prompt, as the editor counts slots. */
  n: number
  kind: SlotKind
  /** Two or three words for its line. */
  label: string
  /** The words between the brackets. */
  words: string
  /** Where it sits in the prompt as typed, brackets included; null when the prompt as read
      doesn't hold the same slots (a saved segment with slots of its own). */
  span?: [number, number] | null
  line?: number | null
  state?: SlotState
  /** Read as one specific thing, fleshed out (the same thing shown different ways), not a kind
      of thing to vary: the reader's reading, or the user's `mode`. */
  one?: boolean
  /** The way of varying the user chose for it, when they chose one. */
  mode?: SlotMode
  /** A named thing the user chose to vary (Add Variety): the kind whose other members come in. */
  kind_of?: string
  /** Its id in the program the prepare named as shown (`from`), when it is the same slot there:
      what was chosen for it and its variants move over by this, not by the id. */
  was?: string
  /** Its id in the program named as shown (`from`) when it is that slot with its words edited
      (<man> to <fit man>): a person's age, gender and descent picks move over by this. Its
      variants don't: they were for the old words. */
  edited?: string
  /** Read as a person (or people): its age, gender and descent can be picked. */
  people?: boolean
  /** Its reading failed: it stands as its words until the next prepare tries again. */
  degraded?: boolean
}

export interface ProgramChoice {
  id: string
  /** A slot's choice: the slot's id. None for a `{a|b}` list. */
  slot?: string
  /** `variants` for a slot, `pick` for the user's own list. */
  kind: 'variants' | 'pick'
  label: string
  /** The user's own `{a|b}` list. */
  source?: 'list'
  line?: number
  /** A list's options (a slot's come with /pools). */
  options?: string[]
  hidden?: boolean
  /** A `{a|b}` list's id in the program named by `from`, when it is the same list there. */
  was?: string
}

/** POST /prompt-programs/prepare. It answers at once from the prompt's parse: every slot,
    each with its state. A prompt with nothing that varies answers
    `{key: null, slots: [], choices: []}`; a format that isn't prepared
    `{key: null, unsupported: mode}`. */
export interface PreparedProgram {
  key: string | null
  /** Stable program identity (excluding tab scope and Fluent chat session), used for
      replay compatibility ("Same draws, new seed") across sessions and pre-upgrade images. */
  replay_key?: string | null
  slots: ProgramSlot[]
  choices: ProgramChoice[]
  /** Some slot is still being read or written. */
  reading?: boolean
  /** Background work for this prompt is running now: look again soon. */
  working?: boolean
  /** The key of the program the request said it shows, when its slots' and lists' `was` say
      which of that program's parts they are. */
  from?: string
  /** Dev dialog only (include_program): what each part was read as, the seeds its variants
      are written from, one draw. */
  readings?: unknown
  seeds?: unknown
  example?: string
}

/** What /prepare answers, before it is known which of its forms this is. */
export type PrepareResponse = Partial<PreparedProgram> & { unsupported?: string; rolled_over?: boolean }

/** The seeds a variant was written with: each only when given. */
export interface VariantSeeds {
  descent?: string
  gender?: string
  age?: string
  core?: string
  idea?: string
}

/** One variant in a slot's pool. A variant's identity is its text. */
export interface Variant {
  text: string
  seeds?: VariantSeeds
  uses?: number
  /** The user's own, added in the picker. */
  own?: boolean
}

/** Descent: a comprehensive list, browsed Region > heritage. */
export interface DescentPicker {
  list: string
  label: string
  /** The facet it is browsed by (`region`). */
  browse: string
  /** Every region, in the list's order, with its heritages. */
  parts: Array<{ id: string; values: string[] }>
  /** What the slot's words allow (all of it when they state no descent). */
  fits?: string[]
  picked?: { values: string[]; groups?: Record<string, string[]> }
  /** heritage -> how many variants in the pool carry it. */
  in_pool?: Record<string, number>
}

/** Gender: a short comprehensive list, shown whole, narrowed to what the words allow. */
export interface GenderPicker {
  list: string
  label: string
  options: string[]
  /** What the slot's words allow of it. */
  fits?: string[]
  picked?: { values: string[] }
  in_pool?: Record<string, number>
}

/** Age: numeric bands; each band's › opens its single years. */
export interface AgePicker {
  list: string
  label: string
  /** The stage ids this person may be. */
  options: string[]
  stages: Array<{ id: string; label: string; span: [number, number]; years: number[] }>
  /** Hidden compatibility mapping for saved choices made with the old life-stage picker. */
  legacy_stages?: Record<string, number[]>
  fits?: string[]
  picked?: { values: string[]; years?: number[] }
  in_pool?: Record<string, number>
  in_pool_years?: Record<string, number>
}

/** One choice's pool in /prompt-programs/pools. A slot's is its variants; a list's, its options. */
export interface ChoicePool {
  kind?: 'variants'
  state?: SlotState
  /** A write is in flight for this slot (a quiet spinner). */
  more?: boolean
  /** The whole pool in pool order (newest last), then the user's own. */
  variants?: Variant[]
  /** The same texts, for code that reads options; a list's options. */
  options: string[]
  /** The slot's choice as the server read it. */
  chosen?: ChoiceState | null
  /** The runs of the slot's words every variant keeps, when the server says. */
  keep?: string[]
  /** A person's comprehensive lists. */
  person?: { descent?: DescentPicker; gender?: GenderPicker; age?: AgePicker }
  /** True while the person picker metadata is still provisional (seed narrowing in flight). */
  person_pending?: boolean
  /** How many variants have been removed from this slot's pool. */
  removed_count?: number
}

/** POST /prompt-programs/pools. `more`: the slots with a write in flight. */
export interface PoolsResponse { choices: Record<string, ChoicePool>; more?: string[] }

/** Seeds the user picked for a person: they steer the draw and the next writes. */
export interface ChoiceSeeds {
  descent?: { values?: string[]; groups?: { region?: string[] } }
  gender?: { values?: string[] }
  /** Life stage ids, and single years. */
  age?: { values?: string[]; years?: number[] }
}

/** What the user chose for one choice. Nothing chosen is no entry at all. */
export interface ChoiceState {
  /** Pinned variants (a list's options): the least-used of them is drawn. */
  values?: string[]
  /** Left out of the prompt (older choices; the picker no longer sets it). */
  off?: boolean
  seeds?: ChoiceSeeds
  /** The user's own variants (a list's own options). */
  add?: string[]
  /** The image a single pin came from: its media id. Never sent. */
  from?: number
  /** How the user chose the slot to vary ('one' or 'kind'), over the reader's reading. */
  mode?: SlotMode
}

/** "Any" is sent as no entry: the server reads `{any: true}` and nothing chosen the same. */

/** choice id -> what is chosen. Stored in promptOptions.programChoices and sent as
    promptOptions.program.choices. */
export type ProgramChoices = Record<string, ChoiceState>
