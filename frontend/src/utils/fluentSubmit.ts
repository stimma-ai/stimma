// Tool View's prompt feature (PROMPT_BRAND): the decisions a run makes about how its
// prompt is sent. Pure, so the matrix is testable without mounting Tool View.

import type { ProgramStatus } from '../composables/usePromptProgram'
import { isInsufficientBalanceCode, isLlmSetupCode } from './llmErrorCodes.ts'
import { imageParts, type ImageWorld } from './fromImage.ts'

/** How the prompt is read for this run. With no chat model, everything but Raw is Direct:
    lists, saved wildcards and segments fill, brackets unwrap, # lines drop, no model.
    Direct with a chat model is improved at Increase Detail, as Fluent is. */
export type PromptWay = 'fluent' | 'direct' | 'raw'

export function effectiveWay(o: { raw: boolean; direct: boolean; llmUnconfigured: boolean }): PromptWay {
  if (o.raw) return 'raw'
  if (o.direct || o.llmUnconfigured) return 'direct'
  return 'fluent'
}

/** The way the prompt menu has chosen, whatever runs (no chat model runs Fluent as Direct). */
export function chosenWay(o: { raw?: boolean; direct?: boolean } | null | undefined): PromptWay {
  return o?.raw ? 'raw' : o?.direct ? 'direct' : 'fluent'
}

/** The saved prompt options that choose `way`, as the prompt menu writes them. */
export function wayOptions(way: PromptWay): { raw: true | undefined; direct: true | undefined } {
  return { raw: way === 'raw' || undefined, direct: way === 'direct' || undefined }
}

/** A recorded way from an image's prompt_metadata, or null when it predates recording. */
export function recordedWay(v: unknown): PromptWay | null {
  return v === 'fluent' || v === 'direct' || v === 'raw' ? v : null
}

export interface PromptOptionsContext {
  /** No chat model at all: the run is Direct whatever is saved. */
  llmUnconfigured: boolean
  toolHasPrompt: boolean
  /** The tool's prompt format can't be prepared (Ideogram JSON, MiniMax H3): the prompt
      is written fuller per image instead, which is what the menu promises there. */
  unsupported: boolean
  /** Direct writes this tool's prompt at Increase Detail: every kind of prompt but
      Ideogram's JSON, which is converted, not written. Absent: true. */
  directDetail?: boolean
  /** Fields the per-image enhancer reads (model, isVideo, mode, …). */
  enhance: Record<string, any>
  /** What the prepared program carries, or undefined when no program runs. */
  program: any
  /** Tab's Fluent session scope key for parent input-role lookup and throwaway finalize forks. */
  fluentScopeKey?: string | null
}

/** The prompt menu's LoRA choices as Fluent sends them: on unless switched off. */
function loraChoices(saved: any): { loraTriggers: boolean; loraNotes: boolean } {
  return { loraTriggers: saved?.loraTriggers !== false, loraNotes: saved?.loraNotes !== false }
}

/** Default Fluent variety (0.0 grounded -> 1.0 wild); matches backend DEFAULT_VARIETY. */
export const DEFAULT_VARIETY = 0.55

/** Clamp a raw variety value into [0, 1], defaulting to DEFAULT_VARIETY. */
export function clampVariety(v: number | null | undefined): number {
  if (typeof v !== 'number' || !Number.isFinite(v)) return DEFAULT_VARIETY
  const c = Math.max(0, Math.min(1, v))
  return Math.round(c * 1000) / 1000
}

/** Coarse pool-write bucket matching backend variety_bucket() so fine slider tweaks
    within a bucket react instantly at draw time without re-triggering /prepare. */
export function varietyBucket(v: number | null | undefined): number {
  const x = clampVariety(v)
  if (x < 0.125) return 0
  if (x < 0.375) return 0.25
  if (x < 0.675) return DEFAULT_VARIETY
  if (x < 0.875) return 0.8
  return 1
}

/** What the editor asks /prompt-programs/prepare with. A program depends on the prompt and
    the tool, never on the model's settings, the LoRAs or the canvas. */
export interface PrepareInputs {
  toolId: string | null
  prompt: string
  projectId: number | null | undefined
  /** {slot id: 'one' | 'kind'}: the slots the user chose to flesh out or vary. A prepare is read
      with them, so a change means preparing again. */
  modes?: Record<string, 'one' | 'kind'>
  /** The tool's attached elements as Fluent's variant writer keeps to them
      ({elements: [{name, instructions: {fluent}}]}): a change means preparing again. */
  elements?: { elements: Array<{ name: string; instructions: { fluent: string } }> } | null
  /** Continuous 0.0–1.0 Fluent variety dial. Fine tweaks within a write bucket react at draw
      time without re-preparing; crossing a bucket prepares the matching pool. */
  variety?: number
  /** Tab's Fluent session scope key (separate from tool_screen chat). */
  scopeKey?: string | null
  /** Attached input images on the tab (triggers parent input-role classification when > 0). */
  inputImageCount?: number
}

/** The body of a prepare (and options, pools, preview) request. */
export function prepareBody(i: PrepareInputs, extra: Record<string, any> = {}): Record<string, any> {
  return {
    tool_id: i.toolId,
    prompt: i.prompt || '',
    project_id: i.projectId ?? null,
    ...(i.modes && Object.keys(i.modes).length ? { choices: Object.fromEntries(Object.entries(i.modes).map(([id, mode]) => [id, { mode }])) } : {}),
    ...(i.elements?.elements?.length ? { element_context: i.elements } : {}),
    ...(i.variety != null ? { variety: clampVariety(i.variety) } : {}),
    ...(i.scopeKey ? { scope_key: i.scopeKey } : {}),
    ...(i.inputImageCount != null ? { input_image_count: i.inputImageCount } : {}),
    ...extra,
  }
}

/** Everything but the prompt text that decides the program: a change means preparing again. */
export function prepareSettingsSig(i: PrepareInputs): string {
  const modes = i.modes && Object.keys(i.modes).length ? Object.fromEntries(Object.entries(i.modes).sort(([a], [b]) => a.localeCompare(b))) : null
  const elements = i.elements?.elements?.length ? i.elements.elements : null
  const vb = varietyBucket(i.variety)
  return JSON.stringify({
    tool: i.toolId,
    ...(modes ? { modes } : {}),
    ...(elements ? { elements } : {}),
    ...(vb !== DEFAULT_VARIETY ? { variety: vb } : {}),
    ...(i.scopeKey ? { scopeKey: i.scopeKey } : {}),
    ...(i.inputImageCount ? { inputImageCount: i.inputImageCount } : {}),
  })
}

/** Whether the prompt in the box still has to be sent for reading: it is stale, or a look-up
    (which never starts reading) answered with something still to read and nothing reading it,
    and this prompt's read hasn't been started: slots not read yet, or readings kept from before
    an edit that the server has yet to check. */
export function readPending(status: ProgramStatus, program: { reading?: boolean; working?: boolean } | null | undefined,
  started: boolean): boolean {
  if (status === 'stale') return true
  return status === 'ready' && !!program?.reading && !program?.working && !started
}

/** The key of the prepared program the editor shows, when it was prepared under the settings
    in effect now: a prepare of an edited prompt sends it, so the slots the edit kept keep their
    readings (and stay ready) while the server checks the edit. */
export function shownKey(program: { key?: string | null } | null | undefined, preparedSig: string | null,
  settingsSig: string): string | null {
  if (!program?.key || !preparedSig) return null
  try {
    return JSON.parse(preparedSig)?.settings === settingsSig ? program.key : null
  } catch {
    return null
  }
}

/** The promptOptions a submit sends, from the ones saved on the tool. */
export function shapePromptOptions(saved: any, c: PromptOptionsContext): any {
  if (!saved) return saved
  // The LoRA choices go explicitly; the backend only adds trigger words when asked to.
  const base = { ...saved, ...loraChoices(saved) }
  if (base.raw) {
    return { ...base, raw: true, autoImprove: { ...base.autoImprove, enabled: false }, translate: { ...base.translate, enabled: false } }
  }
  const way = effectiveWay({ raw: false, direct: !!base.direct, llmUnconfigured: c.llmUnconfigured })
  // Tools with no prompt input have nothing to enhance or translate: stale UI state from
  // another tool never reaches them. With no chat model, the run is Direct, with nothing
  // improved. Direct with a chat model is improved at Increase Detail, on every kind of
  // prompt (an edit, a sound, MiniMax H3) but Ideogram's JSON.
  let enhanceOn = c.toolHasPrompt && !!base.autoImprove?.enabled
    && (way !== 'direct' || (!c.llmUnconfigured && c.directDetail !== false))
  // A tool that can't be prepared hides Increase Detail and says it writes a fuller prompt.
  if (way === 'fluent' && c.unsupported && c.toolHasPrompt) enhanceOn = true
  return {
    ...base,
    autoImprove: { ...base.autoImprove, enabled: enhanceOn, ...c.enhance },
    translate: { ...base.translate, enabled: c.toolHasPrompt && !c.llmUnconfigured && !!base.translate?.enabled },
    program: way === 'direct' ? undefined : c.program,
    ...(c.fluentScopeKey ? { fluentScopeKey: c.fluentScopeKey } : {}),
  }
}

/** What a run's tile says from the click until its job is queued: the prompt step running
    now. `picking`: this image's slots and lists are drawn and checked to fit together.
    `writing`: the chat model writes the prompt out (Detail Medium or High, a translation,
    Ideogram JSON). `queued`: neither, so it is waiting on its job. The server says when a
    step starts (prompt_stage, `generation_prompt_stage`); until then the tile shows
    firstStage's guess. */
export type PromptStage = 'picking' | 'writing' | 'queued'

const STAGE_LABELS: Record<PromptStage, string | null> = {
  picking: 'Picking details…',
  writing: 'Writing your prompt…',
  queued: null,   // the tile's own "Queued…"
}

/** The tile's label and look for a stage: a step's own words with the working spinner, or
    the ordinary queued tile. */
export function stageTile(stage: PromptStage): { label: string | null; status: 'enhancing' | 'queued' } {
  return { label: STAGE_LABELS[stage], status: stage === 'queued' ? 'queued' : 'enhancing' }
}

/** The step a run starts on, from what the editor knows at the click. `varies`: the prompt
    has slots or lists, or isn't read yet (a read prompt with nothing that varies has no key).
    `writes`: the submit asks the chat model to write the prompt. */
export function firstStage(o: { varies: boolean; writes: boolean }): PromptStage {
  if (o.varies) return 'picking'
  return o.writes ? 'writing' : 'queued'
}

/** Whether the prompt may vary: it has slots or lists, or it hasn't been read yet. */
export function promptVaries(status: ProgramStatus, program: { key?: string | null } | null | undefined): boolean {
  return status !== 'ready' || !!program?.key
}

/** Whether a submit's promptOptions ask the chat model to write the prompt. */
export function promptWrites(promptOptions: any): boolean {
  return !!promptOptions?.autoImprove?.enabled || !!promptOptions?.translate?.enabled
}

/** How long the editor waits before looking again while the server is still reading the
    prompt, or still writing variants (`round` counts from 0): soon at first, then slowly, for as
    long as anything is still out. The server also says when something lands
    (`fluent_prompt_changed`), so this is the fallback for when that is missed. */
export function pollDelay(kind: 'reading' | 'pools', round: number): number {
  if (kind === 'reading') return round < 10 ? 1_200 : 5_000
  return round < 15 ? 2_000 : 6_000
}

/** The code a failed prepare request carries. Only no response at all (timeout,
    network) means the chat model couldn't be reached; a server error is just a failure. */
export function prepareErrorCode(e: any): string | undefined {
  const detail = e?.response?.data?.detail
  if (detail && typeof detail === 'object' && detail.code) return detail.code
  return e?.response ? undefined : 'llm_unavailable'
}

/** The codes a prompt that couldn't be read comes back with, from /prompt-programs/prepare
    or a submit that prepared itself: no chat model, or one that didn't answer; a slot
    reading it got wrong (`reader_failed`, HTTP 424); a prompt too long to read; a run that
    waited too long for its reading. */
const PREPARE_CODES = new Set(['llm_not_configured', 'llm_unavailable', 'reader_failed', 'prepare_timeout', 'program_failed', 'prompt_too_long'])
export function isPrepareFailureCode(code: string | null | undefined): boolean {
  return !!code && (PREPARE_CODES.has(code) || isInsufficientBalanceCode(code) || isLlmSetupCode(code))
}

/** What the prompt's status place says while this prompt runs on its words as written,
    by cause: something the user can fix says that, with its one action. Never "nothing ran":
    the run goes ahead. */
export interface FallbackNotice { head: string; body?: string; action: 'retry' | 'settings' | 'none' }

export const WORDS_AS_WRITTEN = 'Using your words as written for now'

export function fallbackNotice(code: string | null | undefined, brand: string): FallbackNotice {
  if (code === 'llm_not_configured' || isLlmSetupCode(code)) return { head: `${brand} needs AI`, body: 'Using your words as written.', action: 'settings' }
  if (isInsufficientBalanceCode(code)) return { head: 'Your chat model has no balance left', body: 'Using your words as written for now.', action: 'settings' }
  if (code === 'prompt_too_long') return { head: 'This prompt is too long to read', body: 'Using your words as written. Shorten it for variety.', action: 'none' }
  if (code === 'llm_unavailable') return { head: 'Can’t reach your AI', body: 'Using your words as written for now.', action: 'retry' }
  return { head: WORDS_AS_WRITTEN, action: 'retry' }
}

/** What an earlier image's draws may still do here. */
export interface RunActions {
  /** "Same draws, new seed": only against the program the image was made from. */
  replay: boolean
  /** Why replay isn't offered, when it isn't. */
  reason?: string
  /** "Use" (from an image): the image was made from slots, and some of what it drew is still
      a part of the prompt. */
  use: boolean
}

export function programRunActions(
  run: any,
  current: { key: string | null; replayKey?: string | null; status: ProgramStatus; world: ImageWorld | null },
): RunActions {
  const use = current.status === 'ready' && !!current.world && imageParts(run, current.world).some(p => p.here)
  if (current.status === 'off') return { replay: false, reason: 'Not available with your current prompt settings.', use }
  const runReplayKey = run?.replay_key ?? run?.key ?? null
  const currentReplayKey = current.replayKey ?? current.key ?? null
  if (!runReplayKey || current.status !== 'ready' || runReplayKey !== currentReplayKey) {
    return { replay: false, reason: 'Your prompt has changed since this image was made.', use }
  }
  return { replay: true, use }
}

export interface SubmissionLiveness {
  unmounted: boolean
  tabClosed: boolean
  currentProfileId: string | null | undefined
  ownerProfileId: string | null | undefined
  foreverSessionId?: number | null
  activeForeverMode?: boolean
  activeForeverSessionId?: number | null
}

/** Whether an in-flight submit (manual or Forever) still belongs to a live tab/profile. */
export function isSubmissionCurrent(state: SubmissionLiveness): boolean {
  if (state.unmounted || state.tabClosed) return false
  if (state.ownerProfileId && state.currentProfileId !== state.ownerProfileId) return false
  if (state.foreverSessionId == null) return true
  return !!state.activeForeverMode && state.foreverSessionId === state.activeForeverSessionId
}
