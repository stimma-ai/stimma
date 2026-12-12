import { computed, nextTick, onUnmounted, ref, watch, type ComputedRef, type Ref } from 'vue'
import axios from 'axios'
import { getApiBase } from '../apiConfig'
import { clampVariety, pollDelay, prepareBody, prepareErrorCode, prepareSettingsSig, readPending, shownKey, type PrepareInputs } from '../utils/fluentSubmit'
import {
  addOwn as addOwnTo, carriedIds, carryChoices, editedIds, keptThroughEdit, cleanState, dropVariant, restoreVariant, followId, isChanged, keptPools, listChoiceAt, lookOf, numberRepeats, optionsOf as optionsIn, poolWithout,
  chosenModes, clearMode as clearModeIn, modeOf as modeIn, readChoices, resetState, setMode as setModeIn, slotIdsOf, wireState, type SlotLookKind,
} from '../utils/programChoices'
import type { ChoicePool, ChoiceState, PoolsResponse, PreparedProgram, PrepareResponse, ProgramChoice, ProgramChoices, ProgramSlot, SlotMode } from '../utils/programWire'
import { findLists, findSlots } from '../utils/promptSyntax'
import { useWebSocket } from './useWebSocket'
import { getCurrentProfileId, useProfile } from './useProfile'
import type { ListLook, SlotLook, SlotMarks } from './promptSlotMarks'
import type { FluentSessionTraceResponse } from '../utils/fluentSessionTrace'
import { isMajorPromptRewrite } from '../utils/promptProgramReset'

export type { ChoicePool, ChoiceState, PreparedProgram, ProgramChoice, ProgramChoices, ProgramSlot } from '../utils/programWire'
export type { FluentSessionTraceResponse } from '../utils/fluentSessionTrace'

/**
 * Fluent slots: in Fluent (not Direct or Raw) the user marks what varies with slots,
 * `<young man>`. Preparing answers at once from the prompt's parse: every slot is known
 * straight away, and fills in as the server reads it and writes its variants in the background
 * (it is looked up again while `working`). A run never waits for it: a slot not written yet goes
 * in as its words. This holds the prepared slots and choices for the current prompt, each slot's
 * pool of variants (/pools), what the user chose (utils/programChoices.ts), how each slot shows
 * in the text, and which row of the list under the prompt is open.
 *
 * What is chosen lives in promptOptions.programChoices, keyed by choice id, so it persists
 * per tool (the tool's shared workspace state) and rides presets with the rest of the
 * prompt's settings. A choice whose slot survives an edit of the prompt keeps it.
 */

export type ProgramStatus = 'off' | 'ready' | 'stale' | 'busy' | 'error'

/** Detail level, by its wire values: off adds nothing, fill is Medium, expand is High. */
export type EnhanceLevel = 'off' | 'fill' | 'expand'

/** What row is open: a slot (by its place in the prompt and its words, so a slot just typed
    opens once it is prepared), or one choice (a list of the user's own). */
export type CardTarget = { slot: { n: number; words: string } } | { choice: string }
export interface OpenCard { target: CardTarget }

interface Options {
  toolId: Ref<string | null>
  prompt: Ref<string>
  enabled: ComputedRef<boolean>
  projectId: Ref<number | null | undefined>
  promptOptions: Ref<any>
  setPromptOptions: (next: any) => void
  /** Whether a prompt found unprepared is read right away: not while the user is in the
      prompt box (it's read when they're done), the tool is still loading, or in the background. */
  prepareWhenFound?: () => boolean
  /** Whether the caret is in the prompt box: an edit there is typing, and nothing is read or
      looked up until it pauses (`TYPING_IDLE_MS`), the caret leaves the slot, or the box. */
  inPrompt?: () => boolean
  /** The tool's attached elements, as Fluent's variant writer keeps to them (useToolElements.fluentContext). */
  elements?: () => PrepareInputs['elements']
  /** Tab's Fluent session scope key (separate from tool_screen chat). */
  scopeKey?: () => string | null | undefined
  /** Owning profile ID for this tab so delayed teardowns never target a newly switched profile. */
  profileId?: () => string | null | undefined
  /** Number of attached input images on the tab (for parent input-role classification). */
  inputImageCount?: Ref<number> | (() => number)
}

/** How long typing in the prompt pauses before it is read: long enough to ride over a breath
    mid-phrase, so a slot isn't read (or shown as being written) half typed. */
const TYPING_IDLE_MS = 1500
// fluent_prompt_changed events behind the first, gathered into one look
const CHANGED_GATHER_MS = 150

/** How often the editor looks for a program the server prepared in the background after a failure. */
const ERROR_POLL_MS = 15_000

export function usePromptProgram(o: Options) {
  const program = ref<PreparedProgram | null>(null)
  const preparedSig = ref<string | null>(null)
  const busy = ref(false)
  const error = ref<{ sig: string; message: string; code?: string } | null>(null)
  // Formats that are still enhanced per image (MiniMax H3, Ideogram JSON) have no program.
  const unsupportedSig = ref<string | null>(null)

  const readInputImageCount = () => {
    const src = o.inputImageCount
    if (src == null) return undefined
    return typeof src === 'function' ? src() : src.value
  }
  const inputs = (): PrepareInputs => ({
    toolId: o.toolId.value,
    prompt: o.prompt.value || '',
    projectId: o.projectId.value,
    modes: chosenModes(states.value),
    elements: o.elements?.() ?? null,
    variety: o.promptOptions.value?.variety,
    scopeKey: o.scopeKey?.() ?? null,
    inputImageCount: readInputImageCount(),
  })
  /** Everything but the prompt text: a prompt prepared under the same settings can still run. */
  const settingsSig = computed(() => prepareSettingsSig(inputs()))
  const signature = computed(() => JSON.stringify({ prompt: (o.prompt.value || '').trim(), settings: settingsSig.value }))
  const status = computed<ProgramStatus>(() => {
    if (!o.enabled.value || !(o.prompt.value || '').trim()) return 'off'
    if (unsupportedSig.value === signature.value) return 'off'
    if (busy.value) return 'busy'
    if (error.value && error.value.sig === signature.value) return 'error'
    return program.value && preparedSig.value === signature.value ? 'ready' : 'stale'
  })

  /** This tool's prompt format can't be prepared (Ideogram JSON, MiniMax H3). */
  const unsupported = computed(() => unsupportedSig.value !== null && unsupportedSig.value === signature.value)

  // What is chosen ---------------------------------------------------------------------

  // A choice saved before Keep my words went (`as_written`) is read as no choice.
  const states = computed<ProgramChoices>(() => readChoices(o.promptOptions.value?.programChoices))

  function writeStates(next: ProgramChoices) {
    o.setPromptOptions({ ...(o.promptOptions.value || {}), programChoices: next })
  }
  /** Set what one choice has chosen (null: nothing). */
  function setState(id: string, s: ChoiceState | null) {
    setStates({ [id]: s })
  }
  /** Set several at once (an image's choices, the agent): one write. The way a slot varies
      (its mode: Add Detail or Add Variety) stays unless the new state says one. */
  function setStates(patch: Record<string, ChoiceState | null>) {
    const next = { ...states.value }
    for (const [id, s] of Object.entries(patch)) {
      const mode = states.value[id]?.mode
      const clean = cleanState(mode && !s?.mode ? { ...(s || {}), mode } : s)
      if (clean) next[id] = clean
      else delete next[id]
    }
    writeStates(next)
  }
  /** Limit a choice to these values; none of them: back to how it starts. */
  function setValues(id: string, values: string[]) {
    const s = states.value[id]
    setState(id, values.length ? { ...(resetState(s) || {}), values } : resetState(s))
  }
  function reset(ids: string[]) {
    setStates(Object.fromEntries(ids.map(id => [id, resetState(states.value[id])])))
  }
  function resetAll() {
    reset(Object.keys(states.value))
  }
  /** What is sent: the choices this program has. */
  const wireChoices = computed<ProgramChoices>(() => {
    const out: ProgramChoices = {}
    for (const [id, s] of Object.entries(states.value)) if (byId.value[id] && s) out[id] = wireState(s)
    return out
  })
  /** Slots that took a person's picks through an edit of their words: once read, one that
      isn't a person any more (<man> to <car>) lets them go. One not read yet, or whose reading
      failed, keeps them for its next try. */
  let seedsThroughEdit = new Set<string>()
  function settleEditedSeeds(p: PreparedProgram) {
    const drop: Record<string, ChoiceState | null> = {}
    const slot = Object.fromEntries((p.slots || []).map(s => [s.id, s]))
    for (const id of [...seedsThroughEdit]) {
      const sl = slot[id]
      if (!sl) { seedsThroughEdit.delete(id); continue }
      if (sl.state === 'reading' || sl.degraded) continue
      seedsThroughEdit.delete(id)
      const s = states.value[id]
      if (!sl.people && s?.seeds) drop[id] = { ...s, seeds: undefined }
    }
    if (Object.keys(drop).length) setStates(drop)
  }
  /** A prepare for the prompt in the box landed: what was chosen follows each part to its id
      there (`ids`, from carriedIds), and choices for parts that went with an edit go. */
  function prune(p: PreparedProgram, ids: Record<string, string> | null, prev: PreparedProgram | null) {
    const next = carryChoices(states.value, ids, prev, p)
    if (ids) seedsThroughEdit = new Set([...seedsThroughEdit].flatMap(id => id in ids ? [ids[id]] : []))
    // A slot whose words were edited (<man> to <fit man>) keeps a person's picks.
    for (const [old, id] of Object.entries(editedIds(prev, p))) {
      const kept = id in next ? null : keptThroughEdit(states.value[old])
      if (!kept) continue
      next[id] = kept
      if (kept.seeds) seedsThroughEdit.add(id)
    }
    const same = Object.keys(next).length === Object.keys(states.value).length
      && Object.entries(next).every(([id, s]) => states.value[id] === s)
    if (!same) writeStates(next)
  }

  function request(extra: Record<string, any> = {}) {
    return prepareBody(inputs(), extra)
  }

  function landed(p: PrepareResponse, sig: string) {
    const got: PreparedProgram = { ...p, key: p.key ?? null, slots: p.slots || [], choices: p.choices || [] }
    const prev = program.value
    const ids = carriedIds(prev, got)
    if (ids) {
      pools.value = carryChoices(pools.value, ids, prev, got)
      fresh.value = carryChoices(fresh.value, ids, prev, got)
    }
    program.value = got
    preparedSig.value = sig
    rolledOverRetriedSig = null
    const landedPrompt = (o.prompt.value || '').trim()
    if (landedPrompt) lastSessionPrompt = landedPrompt
    if (got.working) lastServerSig = sig
    prune(got, ids, prev)
    settleEditedSeeds(got)
  }
  /** A /prepare answer that holds a program: one with slots, or the empty one of a prompt
      with nothing that varies. A cache-only miss is `{key: null}` alone. */
  const holdsProgram = (data: PrepareResponse | null | undefined) => !!data && (!!data.key || Array.isArray(data.slots))

  // Set when this tab's Fluent session ends permanently (tab close / unmount) so queued prepares,
  // in-flight continuations, timers, and focus/WS callbacks cannot reopen a closed scope.
  let sessionEnded = false
  let prepareEpoch = 0
  // Active session reset teardown: new lookups/prepares wait for /end to finish before starting.
  let resetting: Promise<void> | null = null
  let rolledOverRetriedSig: string | null = null
  // Last non-empty prompt seen by the current Fluent session, used to detect prompt clearing
  // or major prompt replacement that should start a fresh session.
  let lastSessionPrompt: string | null = null

  const { currentProfileId } = useProfile()
  const initialProfileId = getCurrentProfileId() ?? null
  const currentOwnerProfileId = (): string | null =>
    (o.profileId !== undefined ? (o.profileId() ?? null) : initialProfileId)
  const profileConfig = (profileId: string | null | undefined = currentOwnerProfileId()) =>
    ({ profileId: profileId ?? '' } as any)
  const profileMatches = computed(() => (currentProfileId.value ?? null) === currentOwnerProfileId())
  const isInactive = () => sessionEnded || !profileMatches.value

  // Typing in the prompt box: nothing is looked up or read while it lasts, and the slot at the
  // caret doesn't show as being written. A pause, leaving the slot or the box ends it.
  const typing = ref(false)
  let typingTimer: ReturnType<typeof setTimeout> | null = null
  function stopTyping() {
    if (typingTimer) clearTimeout(typingTimer)
    typingTimer = null
    typing.value = false
  }
  // Sync, so the look-up below already knows an edit is typing.
  watch(() => o.prompt.value, () => {
    if (isInactive() || !o.inPrompt?.()) { stopTyping(); return }
    if (typingTimer) clearTimeout(typingTimer)
    typing.value = true
    typingTimer = setTimeout(doneTyping, TYPING_IDLE_MS)
  }, { flush: 'sync' })
  onUnmounted(() => { if (typingTimer) clearTimeout(typingTimer) })
  /** The prompt is done for now (a pause, leaving the box, Vim :w, Cmd/Ctrl+Enter): read it. A
      prepare in flight for older text queues this one behind it; a prompt that failed waits
      for an edit. */
  function doneTyping() {
    stopTyping()
    if (isInactive()) return
    const editRolesPending = unsupported.value && (readInputImageCount() ?? 0) > 0
      && o.enabled.value && !!(o.prompt.value || '').trim() && startedSig !== signature.value
    if (status.value === 'busy' || needsRead() || editRolesPending) void prepare()
    else if (!busy.value) {
      const off = status.value === 'off'
      if (needsServerCancel(signature.value, off)) cancelObsoleteOnServer(signature.value, off)
    }
  }
  /** The caret left the slot just typed in, still typing elsewhere: that slot is done, read it. */
  function leftSlot() {
    if (isInactive()) return
    if (status.value === 'busy' || needsRead()) void prepare()
  }

  let lookupId = 0
  /** The server no longer has the program we showed as prepared (its cache was
      cleared or reset): drop it so the next run prepares. */
  function forget(sig: string) {
    if (preparedSig.value !== sig) return
    program.value = null
    preparedSig.value = null
  }
  let lastServerSig: string | null = null
  const needsServerCancel = (sig: string, cancelAll = false) =>
    cancelAll
      ? lastServerSig !== null
      : lastServerSig !== sig && (lastServerSig !== null || (preparedSig.value !== null && preparedSig.value !== sig))
  function cancelObsoleteOnServer(sig: string, cancelAll = false) {
    lastServerSig = cancelAll ? null : sig
    startedSig = null
    if (!scopeKey.value || isInactive()) return
    void axios.post(
      `${getApiBase()}/prompt-programs/prepare`,
      request({
        ...(cancelAll ? { prompt: '' } : {}),
        cache_only: true,
        cancel_obsolete: true,
        key: shownKey(program.value, preparedSig.value, settingsSig.value),
      }),
      profileConfig(),
    ).catch(() => {})
  }

  /** Load the prepared program for the current inputs if the server has one. Never calls a model. */
  async function lookup() {
    if (isInactive() || busy.value) return
    const sig = signature.value
    if (status.value === 'off') {
      if (needsServerCancel(sig, true)) cancelObsoleteOnServer(sig, true)
      return
    }
    const id = ++lookupId
    if (resetting) {
      await resetting
      if (isInactive() || id !== lookupId || sig !== signature.value || status.value === 'off' || busy.value) return
    }
    const curPrompt = (o.prompt.value || '').trim()
    if (curPrompt && lastSessionPrompt === null) lastSessionPrompt = curPrompt
    try {
      const { data } = await axios.post<PrepareResponse>(`${getApiBase()}/prompt-programs/prepare`,
        request({ cache_only: true, key: shownKey(program.value, preparedSig.value, settingsSig.value) }),
        profileConfig())
      if (isInactive() || id !== lookupId || sig !== signature.value || !o.enabled.value || !(o.prompt.value || '').trim()) {
        if (!isInactive() && !busy.value && status.value === 'off' && needsServerCancel(signature.value, true)) {
          cancelObsoleteOnServer(signature.value, true)
        }
        return
      }
      if (data?.rolled_over) {
        if (rolledOverRetriedSig !== sig) {
          rolledOverRetriedSig = sig
          setTimeout(() => {
            if (!isInactive() && sig === signature.value && o.enabled.value && !!(o.prompt.value || '').trim()) void lookup()
          }, 0)
        }
        return
      }
      const replaced = needsServerCancel(sig)
      if (data?.unsupported) {
        unsupportedSig.value = sig
        // Edit tools don't have slots, but with input images and a Fluent session we still
        // run one non-cache-only prepare so the parent chat classifies input-image roles ahead of submit.
        if ((readInputImageCount() ?? 0) > 0 && startedSig !== sig && o.prepareWhenFound?.()) void prepare()
        else if (replaced) cancelObsoleteOnServer(sig, true)
        return
      }
      if (!holdsProgram(data)) {
        forget(sig)
        // Nothing prepared for what's here (a tool just opened, a preset, a remix): read it
        // now, so a run doesn't start by waiting. Not while typing (done typing reads it),
        // and not a prompt that failed (the server retries those).
        if (status.value === 'stale' && o.prepareWhenFound?.()) void prepare()
        else if (replaced) cancelObsoleteOnServer(sig)
        return
      }
      landed(data, sig)
      if (error.value?.sig === sig) error.value = null  // prepared since (the server's background try)
      // Slots the server hasn't been asked to read yet (a tool just opened, a preset): ask now,
      // unless the user is still typing; the answer comes at once and the reading runs behind it.
      if (data.reading && !data.working && o.prepareWhenFound?.() && startedSig !== sig) void prepare()
      else if (replaced) cancelObsoleteOnServer(sig)
      pollReading(data)
    } catch {
      // Not prepared yet: the next run prepares.
    }
  }

  // While the server reads this prompt's slots, look again now and then (slowly after a while,
  // never giving up while it's still reading): slots fill in as each reading lands. The server
  // also says when one lands (fluent_prompt_changed, below).
  let readingTimer: ReturnType<typeof setTimeout> | null = null
  let readingPolls = 0
  let startedSig: string | null = null
  function pollReading(data: PrepareResponse) {
    if (readingTimer) { clearTimeout(readingTimer); readingTimer = null }
    if (isInactive() || !data.working) { readingPolls = 0; return }
    readingTimer = setTimeout(() => { readingTimer = null; if (!isInactive()) void lookup() }, pollDelay('reading', readingPolls++))
  }
  onUnmounted(() => { if (readingTimer) clearTimeout(readingTimer) })

  // The prepare in flight, so concurrent runs wait on it instead of starting another.
  let inFlight: { sig: string; force: boolean; done: Promise<boolean> } | null = null
  // At most one more, for the newest prompt.
  let queued: { done: Promise<boolean> } | null = null

  /** Prepare for the current inputs (the model call happens here, if needed). */
  function prepare(force = false): Promise<boolean> {
    if (isInactive() || !o.enabled.value || !(o.prompt.value || '').trim()) return Promise.resolve(false)
    const sig = signature.value
    if (inFlight && inFlight.sig === sig && (inFlight.force || !force)) return inFlight.done
    if (inFlight) {
      if (!queued) {
        const epoch = prepareEpoch
        const done = inFlight.done.catch(() => false).then(() => {
          if (queued?.done === done) queued = null
          if (isInactive() || epoch !== prepareEpoch) return false
          return prepare(force)
        })
        queued = { done }
      }
      return queued.done
    }
    const done = prepareNow(sig, force).finally(() => { if (inFlight?.done === done) inFlight = null })
    inFlight = { sig, force, done }
    return done
  }

  async function prepareNow(sig: string, force: boolean): Promise<boolean> {
    if (isInactive()) return false
    const epoch = prepareEpoch
    busy.value = true
    startedSig = sig
    lastServerSig = sig
    readingPolls = 0
    lookupId++  // a look-up sent before this answers from before the read started: drop it
    try {
      if (resetting) {
        await resetting
        if (isInactive() || epoch !== prepareEpoch) return false
      }
      if (!o.enabled.value || !(o.prompt.value || '').trim()) {
        if (startedSig === sig) startedSig = null
        if (lastServerSig === sig) lastServerSig = null
        return false
      }
      lastSessionPrompt = (o.prompt.value || '').trim()
      const { data } = await axios.post<PrepareResponse>(`${getApiBase()}/prompt-programs/prepare`,
        request({ force, key: shownKey(program.value, preparedSig.value, settingsSig.value) }),
        profileConfig())
      if (isInactive() || epoch !== prepareEpoch) return false
      if (data?.rolled_over) {
        if (startedSig === sig) startedSig = null
        if (lastServerSig === sig) lastServerSig = null
        if (sig !== signature.value || status.value === 'off') {
          setTimeout(() => { if (!isInactive() && epoch === prepareEpoch) void lookup() }, 0)
        } else if (rolledOverRetriedSig !== sig && o.enabled.value && !!(o.prompt.value || '').trim()) {
          rolledOverRetriedSig = sig
          setTimeout(() => {
            if (!isInactive() && epoch === prepareEpoch && sig === signature.value && o.enabled.value && !!(o.prompt.value || '').trim()) {
              void prepare(force)
            }
          }, 0)
        }
        return false
      }
      if (data?.unsupported) {
        unsupportedSig.value = sig
        lastServerSig = null
        return true
      }
      if (sig !== signature.value || status.value === 'off') {
        // The inputs moved on (or Fluent was disabled) while this ran: look/cancel now.
        setTimeout(() => { if (!isInactive() && epoch === prepareEpoch) void lookup() }, 0)
        return true
      }
      landed(data, sig)
      error.value = null
      pollReading(data)
      return true
    } catch (e: any) {
      if (isInactive() || epoch !== prepareEpoch) return false
      const detail = e?.response?.data?.detail
      const code = prepareErrorCode(e)
      error.value = { sig, code, message: (typeof detail === 'string' ? detail : detail?.message) || 'Couldn’t read this prompt.' }
      if (sig !== signature.value || status.value === 'off') setTimeout(() => { if (!isInactive() && epoch === prepareEpoch) void lookup() }, 0)
      return false
    } finally {
      if (epoch === prepareEpoch && (!inFlight || inFlight.sig === sig)) busy.value = false
    }
  }

  /** The prompt in the box hasn't been sent for reading: stale, or looked up with slots still
      unread and nothing reading them (a look-up never starts reading). */
  function needsRead(): boolean {
    return readPending(status.value, program.value, startedSig === signature.value)
  }

  /** Before a run: start reading the prompt if it isn't yet. A run never waits for it: the
      server draws from whatever of the prompt is read by then (a slot not read yet goes in as
      its words). */
  function ensureReady() {
    if (isInactive()) return
    if (needsRead()) void prepare()
  }

  /** Dev: what each part was read as, the seeds each slot's variants are written from, and
      one draw. */
  async function fetchProgramText(): Promise<{ program: string; reading: unknown }> {
    if (isInactive()) return { program: '', reading: null }
    const sig = signature.value
    const { data } = await axios.post<PrepareResponse>(
      `${getApiBase()}/prompt-programs/prepare`,
      request({ cache_only: true, include_program: true }),
      profileConfig(),
    )
    if (isInactive()) return { program: '', reading: null }
    if (!holdsProgram(data)) forget(sig)
    const program = data?.seeds || data?.example ? JSON.stringify({ seeds: data.seeds ?? null, example: data.example ?? null }, null, 2) : ''
    return { program, reading: data?.readings ?? null }
  }

  /** Dev debugging: a few runs with what is chosen, no model call. */
  async function previewRuns(n = 5): Promise<Array<{ prompt: string; draws: any[] }>> {
    if (isInactive()) return []
    const out = []
    for (let i = 0; i < n; i++) {
      if (isInactive()) break
      const { data } = await axios.post(`${getApiBase()}/prompt-programs/preview`, request({
        cache_only: true, choices: wireChoices.value, seed: Math.floor(Math.random() * 2 ** 31),
      }), profileConfig())
      out.push(data)
    }
    return out
  }

  /** What a submit carries as promptOptions.program. `fixed` replays an earlier image's draws exactly. */
  function payload(fixed?: Record<string, any>, drawSeed?: number) {
    if (status.value === 'off') return undefined
    const v = o.promptOptions.value?.variety
    return {
      enabled: true,
      choices: wireChoices.value,
      ...(v != null ? { variety: clampVariety(v) } : {}),
      ...(fixed ? { fixed } : {}),
      // Its own seed, never the image's. Absent: each image draws fresh.
      ...(drawSeed != null ? { draw_seed: drawSeed } : {}),
    }
  }

  // Slots and choices -----------------------------------------------------------------

  // The same words in brackets twice are two people (or things): when their labels match,
  // they read "Friend 1", "Friend 2", in the prompt's order.
  const slots = computed<ProgramSlot[]>(() => numberRepeats([...(program.value?.slots || [])].sort((a, b) => a.n - b.n)))
  const choices = computed(() => (program.value?.choices || []).filter(c => !c.hidden))
  const byId = computed<Record<string, ProgramChoice>>(() => Object.fromEntries(choices.value.map(c => [c.id, c])))
  const slotById = computed<Record<string, ProgramSlot>>(() => Object.fromEntries(slots.value.map(s => [s.id, s])))

  // Each slot's pool of variants (a list's options), as /pools says now. A slot's first
  // variants keep arriving for a while after preparing, and a pick or More like these writes
  // more: while any is being written, look again now and then (slowly after a while, never
  // giving up while it's still writing), and whenever the server says something landed.
  const pools = ref<Record<string, ChoicePool>>({})
  /** slot id -> the variants More like these just added (marked new in the picker). */
  const fresh = ref<Record<string, string[]>>({})
  let poolsTimer: ReturnType<typeof setTimeout> | null = null
  let poolsId = 0
  const writingNow = (data: PoolsResponse | null | undefined) => !!data?.more?.length
    || Object.values(data?.choices || {}).some(p => p.more || p.state === 'writing' || p.state === 'reading')
  async function fetchPools(rounds = 0) {
    if (poolsTimer) { clearTimeout(poolsTimer); poolsTimer = null }
    // A prompt with nothing that varies has no pools.
    if (isInactive() || status.value !== 'ready' || !program.value?.key) return
    const sig = signature.value
    const id = ++poolsId
    try {
      const { data } = await axios.post<PoolsResponse>(`${getApiBase()}/prompt-programs/pools`,
        request({ key: program.value?.key, choices: wireChoices.value }),
        profileConfig())
      if (isInactive() || id !== poolsId || sig !== signature.value) return
      pools.value = data?.choices || {}
      if (writingNow(data)) poolsTimer = setTimeout(() => { if (!isInactive()) void fetchPools(rounds + 1) }, pollDelay('pools', rounds))
    } catch { /* the variants shown still show */ }
  }
  // A slot's state moving on (read, then written) is news for its pool too.
  const slotStates = computed(() => slots.value.map(s => `${s.id}:${s.state || ''}`).join('|'))
  watch([() => program.value?.key, () => JSON.stringify(wireChoices.value), slotStates], () => { void fetchPools() })
  // A new key (the prompt was edited): the choices it still has keep their variants until the
  // new ones arrive.
  watch(() => program.value?.key, () => { pools.value = keptPools(pools.value, byId.value) })
  onUnmounted(() => { if (poolsTimer) clearTimeout(poolsTimer) })

  function poolOf(c: ProgramChoice | string): ChoicePool | null {
    return pools.value[typeof c === 'string' ? c : c.id] || null
  }
  function optionsOf(c: ProgramChoice): string[] {
    return optionsIn(c, poolOf(c), states.value[c.id])
  }

  /** More like these: the writer writes another batch for the slot, steered by what is picked
      (awaited: about 10 to 20 seconds). The new variants join its pool and are marked new.
      Resolves to how many came back; a chat model that can't be reached rejects. */
  async function moreLikeThese(id: string): Promise<number> {
    if (isInactive()) return 0
    // The prompt may be edited while the batch is written: the answer follows its slot (followId),
    // and is dropped when that slot is gone, never shown on another.
    const start = program.value
    const { data } = await axios.post(`${getApiBase()}/prompt-programs/options`, request({
      cache_only: true, choice_id: id, choices: wireChoices.value, key: start?.key,
    }), profileConfig())
    if (isInactive()) return 0
    const got: string[] = (Array.isArray(data?.options) ? data.options : []).filter((x: unknown) => typeof x === 'string' && x.trim())
    const here = followId(id, start, program.value)
    if (here === null) return 0
    fresh.value = { ...fresh.value, [here]: got }
    await fetchPools()
    const now = followId(id, start, program.value)
    if (now === null) return 0
    // Shown at once even if the pool read back before the batch was stored.
    const p = pools.value[now]
    if (p && got.length) {
      const have = new Set((p.variants || []).map(v => v.text))
      const missing = got.filter(t => !have.has(t))
      if (missing.length) pools.value = { ...pools.value, [now]: { ...p, variants: [...(p.variants || []), ...missing.map(text => ({ text }))], options: [...p.options, ...missing] } }
    }
    return got.length
  }

  /** How a slot varies now (its mode, 'one' or 'kind'): the user's choice, else its reading. */
  function modeOf(id: string): SlotMode {
    return modeIn(slotById.value[id], states.value[id])
  }
  /** Set a slot's mode ('kind': Add Variety on a named thing, 'one': Add Detail): its reading and pool are made again that way (the old ones stay
      for coming back), its picks go. The open row stays on it. */
  function setMode(id: string, mode: SlotMode) {
    if (modeOf(id) === mode) return
    setState(id, setModeIn(states.value[id], mode))
  }
  /** Back to the reader's own reading of a slot (Add Detail after Add Variety): the user's mode
      goes, and its picks with it. */
  function clearMode(id: string) {
    if (!states.value[id]?.mode) return
    // Not through setStates, which keeps a slot's mode.
    const next = { ...states.value }
    const clean = clearModeIn(states.value[id])
    if (clean) next[id] = clean
    else delete next[id]
    writeStates(next)
  }

  /** Add the user's own variant and pin it. */
  function addOwn(id: string, text: string) {
    setState(id, addOwnTo(states.value[id], text))
  }

  /** Drop returns an Undo for exactly the pool request that succeeded, even if the
      prompt changed during the request and we left the new slot untouched. */
  async function removeVariant(id: string, text: string, poolKey?: string) {
    if (isInactive()) return
    const startKey = program.value?.key ?? null
    const startSig = signature.value
    const entry = pools.value[id]?.variants?.find(v => v.text === text)
    const own = !!entry?.own || (!!states.value[id]?.add?.includes(text) && !entry)
    const body = own ? null : request({ key: startKey, choice_id: id, text, ...(poolKey ? { pool_key: poolKey } : {}) })
    if (body) await axios.post(`${getApiBase()}/prompt-programs/remove-variant`, body, profileConfig())
    if (isInactive()) return
    const current = startKey === (program.value?.key ?? null) && startSig === signature.value
    const before = current ? states.value[id] : null
    const start = program.value
    if (current) {
      const now = pools.value[id]
      if (now) pools.value = { ...pools.value, [id]: poolWithout(now, text) }
      if (fresh.value[id]?.includes(text)) fresh.value = { ...fresh.value, [id]: fresh.value[id].filter(t => t !== text) }
      setState(id, dropVariant(before, text))
    }
    return async () => {
      if (isInactive()) return
      if (body) {
        await axios.post(`${getApiBase()}/prompt-programs/unremove-variant`, body, profileConfig())
        if (!isInactive()) await fetchPools()
      }
      const here = followId(id, start, program.value)
      if (!isInactive() && here !== null && (before?.add?.includes(text) || before?.values?.includes(text))) {
        setState(here, restoreVariant(states.value[here], before, text))
      }
    }
  }

  /** Try again: the parts standing as their words because their reading or their variants
      failed are read and written again at once. */
  const retrying = ref(false)
  async function retrySlots(): Promise<void> {
    if (isInactive() || retrying.value) return
    const epoch = prepareEpoch
    const sig = signature.value
    retrying.value = true
    try {
      if (resetting) {
        await resetting
        if (isInactive() || epoch !== prepareEpoch || sig !== signature.value) return
      }
      lastServerSig = sig
      const { data } = await axios.post<PrepareResponse>(`${getApiBase()}/prompt-programs/prepare`,
        request({ retry: true, key: shownKey(program.value, preparedSig.value, settingsSig.value) }),
        profileConfig())
      if (isInactive() || epoch !== prepareEpoch || sig !== signature.value || !holdsProgram(data)) return
      landed(data, sig)
      error.value = null
      pollReading(data)
      void fetchPools()
    } catch (e: any) {
      if (!isInactive() && epoch === prepareEpoch && sig === signature.value) {
        const detail = e?.response?.data?.detail
        error.value = { sig, code: prepareErrorCode(e), message: (typeof detail === 'string' ? detail : detail?.message) || 'Couldn’t read this prompt.' }
      }
    } finally {
      retrying.value = false
    }
  }
  /** The chat model couldn't be reached, the last time it was asked. */
  const unreachable = computed(() => error.value?.sig === signature.value && error.value.code === 'llm_unavailable')

  // How each slot shows in the text --------------------------------------------------------

  /** How the slot stands now: its mark and its row. */
  function lookOfSlot(id: string): SlotLookKind {
    return lookOf(slotById.value[id], states.value[id], pools.value[id])
  }
  /** The prompt's own lists as the editor finds them in the text. */
  const listsInText = computed(() => findLists(o.prompt.value || ''))
  /** The editor's marks: one look per slot of the prepared program, by its place and words. A
      slot the editor has that isn't here yet (just typed) shows as still being written. */
  const marks = computed<SlotMarks | null>(() => {
    if (status.value === 'off') return null
    const looks: SlotLook[] = slots.value.map(s => ({ n: s.n, words: s.words, kind: lookOfSlot(s.id) }))
    // A list looks set once something is chosen for it; it has no state of being written.
    const lists: ListLook[] = []
    listsInText.value.forEach((l, i) => {
      const c = listChoiceAt(listsInText.value, choices.value, i + 1)
      const s = c ? states.value[c.id] : null
      if (!c || !isChanged(s)) return
      lists.push({ n: i + 1, items: l.items, kind: lookOf({ state: 'ready' }, s) })
    })
    return { looks, lists, fallback: 'writing', typing: typing.value }
  })

  // The open row ------------------------------------------------------------------------

  const openCard = ref<OpenCard | null>(null)

  /** The slot a card target names, in the program prepared now: by its place and words,
      else by its words when only one slot has them. Null while it is still being read. */
  function slotFor(t: { n: number; words: string }): ProgramSlot | null {
    const exact = slots.value.find(s => s.n === t.n && s.words === t.words)
    if (exact) return exact
    const same = slots.value.filter(s => s.words === t.words)
    return same.length === 1 ? same[0] : null
  }
  /** The choice id of the open row (null while none is, or its slot isn't prepared yet). */
  const openId = computed<string | null>(() => {
    const t = openCard.value?.target
    if (!t) return null
    return 'choice' in t ? (byId.value[t.choice] ? t.choice : null) : slotFor(t.slot)?.id ?? null
  })
  /** Open a row (a slot's, or a list of the user's own) by its choice id; the open one again
      closes it. */
  function toggleRow(id: string) {
    if (openId.value === id) { close(); return }
    const s = slotById.value[id]
    openCard.value = s ? { target: { slot: { n: s.n, words: s.words } } } : byId.value[id] ? { target: { choice: id } } : null
  }
  /** A slot in the text was clicked, or just made: open its row (the same one again closes it).
      `toggle` false always opens: a slot just added or made. */
  function openEditorSlot(e: { n: number; words: string }, toggle = true) {
    const s = slotFor(e)
    if (toggle && s && openId.value === s.id) { close(); return }
    openCard.value = { target: { slot: { n: e.n, words: e.words } } }
  }
  /** A list of the user's own was clicked in the text: open its row. One the program doesn't
      have yet (just typed) opens once the prompt is read. */
  function openEditorList(e: { n: number }) {
    const c = listChoiceAt(listsInText.value, choices.value, e.n)
    if (c) toggleRow(c.id)
    else if (!isInactive() && needsRead()) void prepare()
  }
  function close() { openCard.value = null }
  // A row waiting on a slot that isn't read yet reads the prompt as soon as the prompt with
  // the slot has reached us (the editor may say so before or after the text changes).
  // Not while typing: the slot may be half typed (done typing reads it).
  watch([openCard, status, typing], () => {
    const t = openCard.value?.target
    if (isInactive() || typing.value) return
    if (t && 'slot' in t && needsRead() && slotFor(t.slot)?.state !== 'ready') void nextTick(() => { if (!isInactive() && needsRead()) void prepare() })
  })
  // A list's row closes itself when its choice goes (a prepare without it).
  watch(() => {
    const t = openCard.value?.target
    return !!t && 'choice' in t && status.value === 'ready' && !byId.value[t.choice]
  }, (gone) => { if (gone) close() }, { flush: 'sync' })

  // Look up a prepared program when the tool or prompt settles (cheap, no model).
  let t: ReturnType<typeof setTimeout> | null = null
  // Look again when the inputs change, and when programs turn back on.
  // Not while typing: done typing reads what's there.
  watch([signature, () => o.enabled.value], () => {
    if (t) clearTimeout(t)
    if (isInactive() || typing.value) return
    t = setTimeout(() => {
      t = null
      if (isInactive()) return
      void lookup()
    }, 400)
  }, { immediate: true })
  // Coming back to the window: the server may have changed under us.
  const onFocus = () => { if (!isInactive()) void lookup() }
  window.addEventListener('focus', onFocus)
  onUnmounted(() => window.removeEventListener('focus', onFocus))
  // The server says this prompt changed (a reading landed, variants were stored, a write
  // ended): look again now. The first after a quiet spell looks at once; the ones behind it
  // within CHANGED_GATHER_MS look once more at its end.
  const ws = useWebSocket()
  let changedTimer: ReturnType<typeof setTimeout> | null = null
  let changedAgain = false
  const lookAgain = () => { if (isInactive()) return; void lookup(); void fetchPools() }
  const onChanged = (data: { key?: string } | null) => {
    if (isInactive() || !data?.key || data.key !== program.value?.key) return
    if (changedTimer) { changedAgain = true; return }
    lookAgain()
    const settle = () => {
      changedTimer = null
      if (isInactive() || !changedAgain) return
      changedAgain = false
      lookAgain()
      changedTimer = setTimeout(settle, CHANGED_GATHER_MS)
    }
    changedTimer = setTimeout(settle, CHANGED_GATHER_MS)
  }
  const onModelChanged = (data: { project_id?: number | null } | null) => {
    if (isInactive()) return
    if (data?.project_id != null && data.project_id !== (o.projectId.value ?? null)) return
    void resetSession()
  }
  ws.on('fluent_prompt_changed', onChanged)
  ws.on('fluent_model_changed', onModelChanged)
  onUnmounted(() => {
    ws.off('fluent_prompt_changed', onChanged)
    ws.off('fluent_model_changed', onModelChanged)
    if (changedTimer) clearTimeout(changedTimer)
  })
  // While this prompt runs on its words as written, the server keeps trying to read it in
  // the background: look now and then, so the editor (and the next run) pick it up.
  let errorPoll: ReturnType<typeof setInterval> | null = null
  watch([status, profileMatches], ([s, matches]) => {
    if (!sessionEnded && matches && s === 'error' && !errorPoll) errorPoll = setInterval(() => { if (!isInactive()) void lookup() }, ERROR_POLL_MS)
    if ((sessionEnded || !matches || s !== 'error') && errorPoll) { clearInterval(errorPoll); errorPoll = null }
  })

  const sessionGeneration = ref(0)
  const sessionBusyResetting = ref(false)
  const sessionClosed = ref(false)
  const sessionSuspended = computed(() => sessionClosed.value || sessionBusyResetting.value || !profileMatches.value)

  function cancelPendingWork(permanent: boolean) {
    if (permanent) {
      sessionEnded = true
      sessionClosed.value = true
      sessionGeneration.value++
    }
    prepareEpoch++
    lookupId++
    poolsId++
    inFlight = null
    queued = null
    busy.value = false
    startedSig = null
    lastServerSig = null
    rolledOverRetriedSig = null
    stopTyping()
    if (readingTimer) { clearTimeout(readingTimer); readingTimer = null }
    if (poolsTimer) { clearTimeout(poolsTimer); poolsTimer = null }
    if (t) { clearTimeout(t); t = null }
    if (changedTimer) { clearTimeout(changedTimer); changedTimer = null }
    changedAgain = false
    if (errorPoll) { clearInterval(errorPoll); errorPoll = null }
  }
  watch(profileMatches, (matches) => {
    if (!matches) cancelPendingWork(false)
  }, { flush: 'sync' })
  onUnmounted(() => cancelPendingWork(true))

  /** Start the tab's Fluent session over (e.g. Remix, Reset to defaults, Reset Fluent,
      cleared/rewritten prompt, tool/project switch): invalidate in-flight work, tear down
      the old scoped chat, then resume preparing the replacement prompt in this live tab. */
  async function resetSession(opts?: { reprepare?: boolean }): Promise<void> {
    if (isInactive()) return
    lastSessionPrompt = null
    sessionGeneration.value++
    cancelPendingWork(false)
    program.value = null
    preparedSig.value = null
    unsupportedSig.value = null
    error.value = null
    pools.value = {}
    fresh.value = {}
    const scopeKey = o.scopeKey?.()
    if (!scopeKey) return
    const profileId = currentOwnerProfileId()
    sessionBusyResetting.value = true
    const epoch = prepareEpoch
    const prev = resetting
    const run = (async () => {
      if (prev) await prev.catch(() => {})
      if (sessionEnded) return
      try {
        await axios.post(`${getApiBase()}/prompt-programs/end`, { scope_key: scopeKey }, profileConfig(profileId))
      } catch {
        // Best-effort teardown; idle sweep cleans up any remaining scoped chat.
      }
    })()
    resetting = run
    try {
      await run
    } finally {
      if (resetting === run) {
        resetting = null
        sessionBusyResetting.value = false
      }
      if (!isInactive() && epoch === prepareEpoch) {
        if (t) { clearTimeout(t); t = null }
        if ((o.prompt.value || '').trim()) {
          if (opts?.reprepare && o.enabled.value) void prepare(true)
          else void lookup()
        }
      }
    }
  }

  // Clearing the prompt or replacing it with an unrelated prompt starts a fresh Fluent session
  // so old prompt history never bleeds into the new prompt's parent chat.
  watch(() => (o.prompt.value || '').trim(), (next) => {
    if (isInactive() || !o.enabled.value || !o.scopeKey?.()) return
    if (lastSessionPrompt === null) return
    if (!next || isMajorPromptRewrite(lastSessionPrompt, next)) {
      void resetSession()
    }
  }, { flush: 'sync' })

  // Switching the active tool or project on the same tab starts a fresh Fluent session.
  watch(
    () => [o.toolId.value || null, o.projectId?.value ?? null] as const,
    ([nextTool, nextProject], prev) => {
      if (!prev || isInactive() || !o.scopeKey?.()) return
      const [prevTool, prevProject] = prev
      const toolChanged = prevTool !== null && nextTool !== null && prevTool !== nextTool
      const projectChanged = prevProject !== nextProject
      if (!toolChanged && !projectChanged) return
      if (lastSessionPrompt !== null || program.value !== null || lastServerSig !== null) {
        void resetSession()
      }
    },
  )

  /** Permanently end this tab's Fluent scoped chat and clear its server-side session state. */
  async function endSession(): Promise<void> {
    cancelPendingWork(true)
    const scopeKey = o.scopeKey?.()
    if (!scopeKey) return
    const profileId = currentOwnerProfileId()
    const pendingReset = resetting
    if (pendingReset) {
      try { await pendingReset } catch { /* ignore */ }
    }
    try {
      await axios.post(`${getApiBase()}/prompt-programs/end`, { scope_key: scopeKey }, profileConfig(profileId))
    } catch {
      // Best-effort teardown; idle sweep cleans up any remaining scoped chat.
    }
  }

  const scopeKey = computed<string | null>(() => {
    const raw = o.scopeKey?.()
    if (typeof raw !== 'string') return null
    const cleaned = raw.trim()
    return cleaned || null
  })

  /** Read-only developer inspection of this tab's Fluent sessions, parent turns, and ephemeral forks. */
  async function fetchSessionTrace(signal?: AbortSignal): Promise<FluentSessionTraceResponse | null> {
    if (isInactive()) return null
    const sk = scopeKey.value
    if (!sk) return null
    const profileId = currentOwnerProfileId()
    const { data } = await axios.get<FluentSessionTraceResponse>(
      `${getApiBase()}/prompt-programs/session-trace`,
      {
        ...profileConfig(profileId),
        params: { scope_key: sk },
        ...(signal ? { signal } : {}),
      },
    )
    if (isInactive()) return null
    return data
  }

  return {
    program, status, error, unsupported, typing, doneTyping, leftSlot, slots, choices, byId, slotById, pools, fresh, states, openCard, openId, marks,
    scopeKey, sessionGeneration, sessionSuspended,
    lookup, prepare, resetSession, endSession, fetchPools, fetchSessionTrace, needsRead, ensureReady, payload, fetchProgramText, previewRuns,
    poolOf, optionsOf, moreLikeThese, addOwn, removeVariant, modeOf, setMode, clearMode, retrySlots, retrying, unreachable, setState, setStates, setValues, reset, resetAll, lookOfSlot,
    slotFor, toggleRow, openEditorList, openEditorSlot, close,
  }
}

export type PromptProgram = ReturnType<typeof usePromptProgram>

