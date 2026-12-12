/**
 * Elements attached to a tool (ToolView's Elements section and the element browsers in
 * Reference images).
 *
 * The attached elements ride the tool's state (globalPrefs.elements). The resolver
 * (POST /api/elements/resolve) answers with every image each element has and which go
 * out with the run for the current prompt.
 *
 * Images: the element never writes into the user's images (globalPrefs.inputImages). Its
 * images show in a browser at the top of Reference images, the ones in use checked. The
 * check is the only per-image control: checking or unchecking is remembered (`on`/`off`)
 * and the element keeps choosing among the untouched images as the prompt changes. Run
 * sends the user's images first, then each element's checked images (elementImages), so
 * "image 1" is always the user's own first image.
 *
 * The tool's limit: the user's checks are placed before any element's own picks, so a
 * check at the limit bumps the element's least relevant untouched pick. Only when every
 * checked image is the user's own choice does the check not take, and the browser says
 * "This tool takes up to N images" for a few seconds.
 *
 * LoRAs: an element's LoRA is a normal row in the tool's LoRA list, appended, with the
 * row's element tag. Turning it off is remembered; a weight change is kept and the row
 * stays the element's; removing the element removes its row. A LoRA the user already had
 * stays theirs (no tag, not removed).
 *
 * Re-resolving is immediate on attach/detach, checks, the user's image count and the tool;
 * debounced while typing or changing parameters. Run waits for the plan made for the inputs
 * as they are now (ensureResolved), so stale images never go out.
 */

import axios from 'axios'
import { addToast } from './useToasts'
import { computed, inject, nextTick, onUnmounted, provide, ref, watch, type InjectionKey, type Ref } from 'vue'
import { getCurrentProfileId, useProfile } from './useProfile'
import { makeStorageKey } from '../utils/storageKeys'
import { syncedStorage } from '../utils/workspaceStore'
import {
  checkedRefs, elementOwnedLoraPaths, handoffHolds, restoredLoraRows, observeLoraEdits, planCheck, refId, renderGuidance, slotItemFor, syncElementLoras,
  type ElementLora, type ImageChoice, type LineageElement, type LoraItem, type RefKey, type ResolvedLora, type ResolvedRef, type SlotItem,
} from '../utils/elementSlots'

export type { LineageElement, ResolvedLora, ResolvedRef } from '../utils/elementSlots'
export { withoutElementInputs, withoutElements } from '../utils/elementSlots'

export interface AttachedElement {
  asset_id: number
  revision_id?: number | null
  name: string
  kind: string
  /** The element's card image (its cover). */
  media_id?: number | null
}

export interface ElementsPrefs {
  attached: AttachedElement[]
  /** The user's checks and unchecks of element images. */
  images: ImageChoice[]
  /** The element LoRAs in this tool's LoRA list. */
  loras: ElementLora[]
}

/** One of an element's images, as the resolver lists it. */
export interface ElementMember {
  member_key: string
  title: string
  labels: string[]
  usage_hint: string
  asset_id: number | null
  media_id: number
  file_hash?: string | null
  file_format?: string | null
  width?: number | null
  height?: number | null
  is_cover?: boolean
}

export interface ResolvedElement {
  asset_id: number
  revision_id: number
  name: string
  kind: string
  /** The element's own library item (opens it). */
  media_id?: number | null
  cover_media_id?: number | null
  instructions: Record<string, string>
  members?: ElementMember[]
  lora_elsewhere?: boolean
  prompt_only?: boolean
}

export interface ResolutionPlan {
  mode: 'deterministic' | 'cached' | 'resolved' | 'fallback'
  key: string
  selected_refs: ResolvedRef[]
  selected_loras: ResolvedLora[]
  resolved_guidance: string
  warnings: string[]
  elements: ResolvedElement[]
}

/** What a tool hop carries: the elements and the user's checks (each tool keeps its own LoRAs). */
export interface CarriedElements { attached: AttachedElement[]; images: ImageChoice[] }

export function emptyElementsPrefs(): ElementsPrefs {
  return { attached: [], images: [], loras: [] }
}

export function normalizeElementsPrefs(value: any): ElementsPrefs {
  const v = value && typeof value === 'object' ? value : {}
  const list = (x: any) => (Array.isArray(x) ? x : [])
  const images: ImageChoice[] = list(v.images)
  const loras: ElementLora[] = list(v.loras)
  // The first version kept picks in the user's images: its removed picks are unchecks, and
  // its LoRA picks are the element's rows. (Its kept picks are the user's images now.)
  for (const x of list(v.excluded)) {
    if (x?.kind === 'ref' && x.key) images.push({ element_asset_id: x.element_asset_id, key: x.key, state: 'off' })
    // A LoRA the user turned off or removed stays off (its row isn't known: no path).
    if (x?.kind === 'lora' && x.key) loras.push({ element_asset_id: x.element_asset_id, lora_key: x.key, path: '', weight: 0, off: true })
  }
  for (const l of list(v.loraPicks)) {
    if (l?.path) loras.push({ element_asset_id: l.element_asset_id, lora_key: l.lora_key, path: l.path, weight: l.weight, prior: !!l.prior })
  }
  return { attached: list(v.attached), images, loras }
}

// --- Recently used elements (the picker's "Used before") ----------------------------------

const RECENT_KEY = () => makeStorageKey('media_picker', 'recent_elements')

export function recentElementIds(): number[] {
  try {
    const parsed = JSON.parse(syncedStorage.getItem(RECENT_KEY()) || '[]')
    return Array.isArray(parsed) ? parsed.filter((x: any) => typeof x === 'number') : []
  } catch { return [] }
}

export function recordElementUse(assetId: number) {
  try {
    const ids = [assetId, ...recentElementIds().filter(id => id !== assetId)].slice(0, 60)
    syncedStorage.setItem(RECENT_KEY(), JSON.stringify(ids))
  } catch {}
}

// --- The composable ------------------------------------------------------------------------

export interface ToolElementsOptions {
  globalPrefs: Ref<any>
  toolLoras: Ref<LoraItem[]>
  toolId: () => string | null
  taskType: () => string | null
  /** Max images Run sends in the image slot now (0: element images can't go). */
  maxRefs: () => number
  /** Whether element images may go out now (an image slot, not batch mode or a mask). */
  refsAllowed: () => boolean
  /** Whether the tool has a reference-image slot at all. */
  takesImages?: () => boolean
  /** Take LoRA rows out of the tool's pool for good (the element's own rows it removes). */
  removeLoraRows?: (paths: string[]) => void
  parameters: () => Record<string, any>
  projectId: () => number | null
  /** Tab's Fluent session scope key (routes non-deterministic element resolution through the Fluent parent chat). */
  scopeKey?: () => string | null | undefined
  /** Owning profile ID for this tab so profile switches before unmount never leak prompts. */
  profileId?: () => string | null | undefined
  debounceMs?: number
  noticeMs?: number
}

export function useToolElements(opts: ToolElementsOptions) {
  const debounceMs = opts.debounceMs ?? 700
  const noticeMs = opts.noticeMs ?? 3000
  const prefs = computed<ElementsPrefs>(() => normalizeElementsPrefs(opts.globalPrefs.value.elements))
  const plan = ref<ResolutionPlan | null>(null)
  const working = ref(false)
  /** Element picks a check just displaced, until the next plan accounts for it. */
  const bumped = ref(new Set<string>())
  /** A brief note at one element's browser (the tool's limit). */
  const notice = ref<{ assetId: number; text: string } | null>(null)
  let noticeTimer: ReturnType<typeof setTimeout> | null = null
  let inflight: Promise<ResolutionPlan | null> | null = null
  let timer: ReturnType<typeof setTimeout> | null = null
  let spinnerTimer: ReturnType<typeof setTimeout> | null = null
  let applying = false
  let generation = 0
  // The inputs (inputKey) the current plan, and the request in flight, were made for.
  const planKey = ref<string | null>(null)
  let inflightKey: string | null = null

  function write(next: ElementsPrefs) {
    opts.globalPrefs.value.elements = next.attached.length ? next : null
  }

  /** The tool's LoRA list after the element changed its own rows; rows it took out leave the pool too. */
  function setList(next: LoraItem[]) {
    if (next === opts.toolLoras.value) return
    const kept = new Set(next.map(l => l.lora))
    const gone = opts.toolLoras.value.map(l => l.lora).filter(path => path && !kept.has(path))
    applying = true
    opts.toolLoras.value = next
    if (gone.length) opts.removeLoraRows?.(gone)
    nextTick(() => { applying = false })
  }

  // The first version's picks lived in the user's images: take them back out, once.
  watch(() => opts.globalPrefs.value.elements, (raw) => {
    if (!raw || !Array.isArray(raw.refPicks) && !Array.isArray(raw.kept)) return
    const placed = new Set((raw.refPicks || []).map((r: any) => r?.mediaId).filter((id: any) => id != null))
    const items = (opts.globalPrefs.value.inputImages || []) as SlotItem[]
    if (placed.size) opts.globalPrefs.value.inputImages = items.filter(i => i.mediaId == null || !placed.has(i.mediaId))
    write(normalizeElementsPrefs(raw))
  }, { immediate: true })

  const attached = computed(() => prefs.value.attached)
  const userImages = computed(() => (opts.globalPrefs.value.inputImages || []) as SlotItem[])
  const userCount = () => (opts.refsAllowed() ? userImages.value.length : 0)

  function attach(el: AttachedElement) {
    const p = prefs.value
    if (p.attached.some(a => a.asset_id === el.asset_id)) return
    recordElementUse(el.asset_id)
    write({ ...p, attached: [...p.attached, el] })
  }

  /** Removing an element takes its checks and the LoRA rows it added. */
  function detach(assetId: number) {
    const p = prefs.value
    const gone = p.loras.filter(l => l.element_asset_id === assetId && !l.prior && !l.removed && l.path).map(l => l.path)
    applying = true
    if (gone.length) setList(opts.toolLoras.value.filter(l => !gone.includes(l.lora)))
    write({
      attached: p.attached.filter(a => a.asset_id !== assetId),
      images: p.images.filter(c => c.element_asset_id !== assetId),
      loras: p.loras.filter(l => l.element_asset_id !== assetId),
    })
    nextTick(() => { applying = false })
  }

  function elementById(id: number) {
    return prefs.value.attached.find(a => a.asset_id === id) ?? null
  }

  const resolved = (assetId: number) => plan.value?.elements.find(e => e.asset_id === assetId) ?? null

  // --- the element's images ---------------------------------------------------------------

  /** Every image the element has (empty until the first plan). */
  function membersFor(assetId: number): ElementMember[] {
    return resolved(assetId)?.members ?? []
  }

  const membership = computed(() => new Map(
    (plan.value?.elements ?? []).map(e => [e.asset_id, new Set((e.members ?? []).map(m => m.member_key))]),
  ))

  /** What's checked now, in the order Run sends it. */
  const checked = computed<RefKey[]>(() => {
    if (!opts.refsAllowed() || !prefs.value.attached.length) return []
    return checkedRefs({
      attached: prefs.value.attached.map(a => a.asset_id),
      choices: prefs.value.images,
      members: membership.value,
      selected: plan.value?.selected_refs ?? [],
      cap: opts.maxRefs() - userCount(),
      bumped: bumped.value,
    })
  })
  const checkedIds = computed(() => new Set(checked.value.map(refId)))

  const isChecked = (assetId: number, key: string) => checkedIds.value.has(`${assetId}:${key}`)

  /** Who checked a tile: the user, or the element for this prompt. */
  function pickedBy(assetId: number, key: string): 'you' | 'prompt' | null {
    const r = checked.value.find(x => x.element_asset_id === assetId && x.member_key === key)
    return r ? (r.pinned ? 'you' : 'prompt') : null
  }

  function setChoice(assetId: number, key: string, state: ImageChoice['state']) {
    const p = prefs.value
    const rest = p.images.filter(c => !(c.element_asset_id === assetId && c.key === key))
    write({ ...p, images: [...rest, { element_asset_id: assetId, key, state }] })
  }

  function say(assetId: number, text: string) {
    if (noticeTimer) clearTimeout(noticeTimer)
    notice.value = { assetId, text }
    noticeTimer = setTimeout(() => { notice.value = null }, noticeMs)
  }
  const noticeFor = (assetId: number) => (notice.value?.assetId === assetId ? notice.value.text : '')

  /** Check or uncheck one of the element's images; the element remembers it. */
  function toggleImage(assetId: number, key: string) {
    if (isChecked(assetId, key)) {
      setChoice(assetId, key, 'off')
      return
    }
    const max = opts.maxRefs()
    const result = planCheck({ assetId, checked: checked.value, userCount: userCount(), max })
    if (!result.ok) {
      say(assetId, `This tool takes up to ${max} image${max === 1 ? '' : 's'}`)
      return
    }
    if (result.bump) bumped.value = new Set([...bumped.value, refId(result.bump)])
    setChoice(assetId, key, 'on')
  }

  const hasOverrides = (assetId: number) => prefs.value.images.some(c => c.element_asset_id === assetId)

  /** Forget the user's checks and unchecks for this element: it picks for the prompt again. */
  function resetChoices(assetId: number) {
    const p = prefs.value
    write({ ...p, images: p.images.filter(c => c.element_asset_id !== assetId) })
  }

  /** The images the elements send, for the section's count. */
  const elementImageCount = computed(() => checked.value.length)

  /** The elements' checked images that go out, in order (needs a current plan for their files). */
  function sentRefs(): ResolvedRef[] {
    if (!opts.refsAllowed()) return []
    const byId = new Map((plan.value?.selected_refs ?? []).map(r => [refId(r), r]))
    return checked.value.flatMap(k => {
      const r = byId.get(refId(k))
      return r?.file_path ? [r] : []
    })
  }

  /** The elements' checked images as Run's input images, after the user's. */
  function elementImages(): SlotItem[] {
    return sentRefs().map(slotItemFor)
  }

  /** The element's own library item, to open it. */
  const elementMediaId = (assetId: number) => resolved(assetId)?.media_id ?? null

  /** The one note an Elements row needs, if any (its kind line). */
  function noteFor(assetId: number) {
    const e = resolved(assetId)
    if (!e) return ''
    if ((e.members?.length ?? 0) > 0 && opts.takesImages && !opts.takesImages()) return 'This tool doesn’t take images'
    if (e.lora_elsewhere) return 'LoRA is for another model'
    if (e.prompt_only && !opts.globalPrefs.value.promptOptions?.autoImprove?.enabled) return 'Turn on Enhance to use it'
    return ''
  }

  // --- LoRAs ---------------------------------------------------------------------------------

  /** The element whose row this is (null for the user's own rows, and LoRAs they already had). */
  function forLora(path: string | null | undefined) {
    if (!path) return null
    const l = prefs.value.loras.find(x => x.path === path && !x.prior && !x.removed)
    return l ? elementById(l.element_asset_id) : null
  }

  /** LoRA rows the elements added (left behind by a hop or a preset). */
  const ownedLoraPaths = () => elementOwnedLoraPaths(prefs.value.loras)

  // --- resolving -------------------------------------------------------------------------------

  function requestBody() {
    const p = prefs.value
    const refsAllowed = opts.refsAllowed()
    const pair = (assetId: number, field: string, key: string) => ({ element_asset_id: assetId, [field]: key })
    const order = new Map(p.attached.map((a, i) => [a.asset_id, i]))
    const ons = p.images.filter(c => c.state === 'on' && order.has(c.element_asset_id))
      .sort((a, b) => order.get(a.element_asset_id)! - order.get(b.element_asset_id)!)
    const scopeKey = opts.scopeKey?.() || null
    return {
      elements: p.attached.map(a => ({ asset_id: a.asset_id, revision_id: a.revision_id ?? null })),
      tool_id: opts.toolId(),
      task_type: opts.taskType(),
      prompt: opts.globalPrefs.value.prompt || '',
      parameters: opts.parameters(),
      enhance_enabled: !!opts.globalPrefs.value.promptOptions?.autoImprove?.enabled,
      project_id: opts.projectId(),
      ...(scopeKey ? { scope_key: scopeKey } : {}),
      overrides: {
        user_ref_count: refsAllowed ? userImages.value.length : 0,
        // With no image slot to fill (batch mode, a mask), the elements send no images.
        max_ref_images: refsAllowed ? opts.maxRefs() : 0,
        pinned_refs: ons.map(c => pair(c.element_asset_id, 'member_key', c.key)),
        excluded_refs: p.images.filter(c => c.state === 'off').map(c => pair(c.element_asset_id, 'member_key', c.key)),
        // A LoRA row the user switched off or removed: the instructions read it as off.
        excluded_loras: p.loras.filter(l => l.off || l.removed).map(l => pair(l.element_asset_id, 'lora_key', l.lora_key)),
      },
    }
  }

  /** What a plan depends on: the request, less the revisions a plan reports back. */
  function inputKey(body = requestBody()) {
    return JSON.stringify({ ...body, elements: body.elements.map(e => e.asset_id) })
  }

  /** The inputs changed: the request in flight answers for inputs that are gone. */
  function invalidate() {
    generation++
    inflight = null
    inflightKey = null
    working.value = false
  }

  function apply(result: ResolutionPlan) {
    const p = prefs.value
    applying = true
    const synced = syncElementLoras(opts.toolLoras.value, p.loras, result.selected_loras, p.attached.map(a => a.asset_id))
    setList(synced.list)
    const revisions = new Map(result.elements.map(e => [e.asset_id, e]))
    const next = {
      ...p,
      attached: p.attached.map(a => {
        const r = revisions.get(a.asset_id)
        return r ? {
          ...a, revision_id: r.revision_id, name: r.name || a.name, kind: r.kind || a.kind,
          media_id: a.media_id ?? r.cover_media_id ?? r.media_id ?? null,
        } : a
      }),
      loras: synced.tracked,
    }
    if (JSON.stringify(next) !== JSON.stringify(p)) write(next)
    plan.value = result
    bumped.value = new Set()
    nextTick(() => { applying = false })
  }

  const { currentProfileId } = useProfile()
  const initialProfileId = getCurrentProfileId() ?? null
  const ownerProfileId = () => (opts.profileId !== undefined ? (opts.profileId() ?? null) : initialProfileId)
  const profileMatches = computed(() => (currentProfileId.value ?? null) === ownerProfileId())

  let closed = false
  const isInactive = () => closed || !profileMatches.value
  let holdWaiters: Array<() => void> = []
  function wakeHoldWaiters() {
    if (!holdWaiters.length) return
    const list = holdWaiters
    holdWaiters = []
    for (const resolve of list) resolve()
  }
  function waitForHolds(): Promise<void> {
    if (isInactive() || !holds.held()) return Promise.resolve()
    return new Promise(resolve => { holdWaiters.push(resolve) })
  }

  function cancelPending() {
    immediatePending = false
    if (timer) { clearTimeout(timer); timer = null }
    if (spinnerTimer) { clearTimeout(spinnerTimer); spinnerTimer = null }
    invalidate()
    wakeHoldWaiters()
  }

  function closeSession() {
    closed = true
    cancelPending()
  }
  watch(profileMatches, (matches) => {
    if (!matches) cancelPending()
  }, { flush: 'sync' })
  onUnmounted(closeSession)

  async function resolveNow(): Promise<ResolutionPlan | null> {
    if (timer) { clearTimeout(timer); timer = null }
    if (isInactive()) return null
    const gen = ++generation
    if (!prefs.value.attached.length || !opts.toolId()) {
      if (prefs.value.loras.length) {
        apply({ mode: 'deterministic', key: '', selected_refs: [], selected_loras: [], resolved_guidance: '', warnings: [], elements: [] })
      }
      plan.value = null
      planKey.value = null
      working.value = false
      return null
    }
    const body = requestBody()
    const key = inputKey(body)
    if (spinnerTimer) clearTimeout(spinnerTimer)
    spinnerTimer = setTimeout(() => { if (!isInactive() && gen === generation && inflight) working.value = true }, 150)
    const request = (async () => {
      try {
        const { data } = await axios.post('/api/elements/resolve', body, { profileId: ownerProfileId() ?? '' } as any)
        if (isInactive() || gen !== generation || inputKey() !== key) return null   // the inputs moved on; Run's gate asks again
        apply(data as ResolutionPlan)
        planKey.value = key
        if ((data as ResolutionPlan).warnings?.length) console.info('[elements]', (data as ResolutionPlan).warnings.join(' '))
        return data as ResolutionPlan
      } catch (e) {
        // Resolving never blocks a run: the images stay as they are.
        console.warn('[elements] resolve failed', e)
        if (!isInactive() && gen === generation) planKey.value = null
        return null
      } finally {
        if (gen === generation) {
          working.value = false
          inflight = null
          inflightKey = null
        }
      }
    })()
    inflight = request
    inflightKey = key
    return request
  }

  // Immediate requests made in one tick go out once, after the tick's changes settle (a
  // hop restores elements, images and LoRAs together: one resolution, with all of them).
  let immediatePending = false
  // Between beginRestore() and the restore: the incoming LoRA list isn't the user's edit.
  let restoring = false
  // Handoffs (hop, Remix) on their way: nothing resolves until the last one lands. Each
  // handoff takes its own hold (holdForHandoff) and releases only that one (endRestore).
  const holds = handoffHolds()
  function resolveIfNeeded() {
    if (isInactive() || holds.held()) return
    const key = inputKey()
    if (key === planKey.value) {
      if (inflight && inflightKey !== key) invalidate()
      return
    }
    if (inflight && inflightKey === key) return
    void resolveNow()
  }

  function schedule(immediate: boolean, force = false) {
    if (isInactive()) return
    // A hop or Remix is about to land: it picks once, when it has restored everything.
    if (!force && holds.held()) return
    if (timer) { clearTimeout(timer); timer = null }
    if (immediate) {
      if (immediatePending) return
      immediatePending = true
      nextTick(() => {
        immediatePending = false
        // A newer handoff took a hold meanwhile, or Run's ensureResolved already started it.
        resolveIfNeeded()
      })
      return
    }
    // One already goes out after this tick, with every change made in it.
    if (immediatePending) return
    timer = setTimeout(() => { timer = null; resolveIfNeeded() }, debounceMs)
  }

  /** Run's gate: the plan made for the inputs (prompt, images, checks, parameters) as they are now. */
  async function ensureResolved(): Promise<ResolutionPlan | null> {
    if (isInactive()) return null
    // An answer can land after another edit: look again (a few times at most; never blocks a run).
    for (let attempt = 0; attempt < 3; attempt++) {
      if (holds.held()) await waitForHolds()
      if (isInactive() || !prefs.value.attached.length || !opts.toolId()) return null
      const key = inputKey()
      if (key === planKey.value && plan.value?.mode !== 'fallback') {
        if (timer) { clearTimeout(timer); timer = null }
        if (inflight && inflightKey !== key) invalidate()
        return plan.value
      }
      const result = await (inflight && inflightKey === key ? inflight : resolveNow())
      // A fallback is safe for these inputs, but the next Run should try the assistant again.
      if (result?.mode === 'fallback' && !isInactive() && inputKey() === key) {
        addToast(result.warnings?.join(' ') || 'Using the main Element images because the assistant was unavailable.', 'warning')
        return result
      }
      if (!result && !isInactive() && inputKey() === key && !inflight) break
    }
    if (isInactive()) return null
    if (planKey.value === inputKey()) return plan.value
    if (prefs.value.attached.length) addToast('Couldn’t refresh Elements. Running without their prompt instructions.', 'warning')
    return null
  }

  // Immediate on attach/detach, checks, the tool and the user's image count (what they own
  // sets the room); debounced while typing or changing the size. Any change voids the request
  // in flight at once, so Run never takes a plan made for inputs that are gone.
  const structuralKey = computed(() => {
    const body = requestBody()
    return JSON.stringify({
      a: prefs.value.attached.map(a => a.asset_id), t: opts.toolId(), e: body.enhance_enabled, o: body.overrides,
    })
  })
  watch(structuralKey, () => schedule(true), { immediate: true })
  watch(
    () => JSON.stringify([opts.globalPrefs.value.prompt || '', opts.parameters()]),
    () => {
      if (!prefs.value.attached.length) return
      if (inflight) invalidate()
      schedule(false)
    },
  )
  // What the user does to an element's LoRA row: off is remembered, a new weight is kept,
  // removed isn't put back.
  watch(
    () => opts.toolLoras.value.map(l => [l.lora, l.weight, l.enabled]),
    () => {
      if (applying || restoring) return
      const p = prefs.value
      if (!p.loras.length) return
      const next = observeLoraEdits(opts.toolLoras.value, p.loras)
      if (next) write({ ...p, loras: next })
    },
    { deep: true },
  )

  // --- what Run and the agent read --------------------------------------------------------------

  // Keep image choices available while refreshing, but never send prose for old inputs.
  const writerPlan = computed(() => {
    if (!plan.value || planKey.value !== inputKey()) return null
    const ids = new Set(prefs.value.attached.map(a => a.asset_id))
    return { ...plan.value, elements: plan.value.elements.filter(e => ids.has(e.asset_id)) }
  })

  /** What the prompt writers read (promptOptions.elementContext). */
  function elementContext(numberImages = false) {
    const current = writerPlan.value
    if (!current || !current.elements.length) return null
    // A deterministic plan can have no prose guidance. The Ideogram writer
    // still needs to associate names with the checked images in submit order.
    const labels = numberImages ? sentRefs().map((r, i) =>
      `Image ${userImages.value.length + i + 1}: ${resolved(r.element_asset_id)?.name}`) : []
    return {
      guidance: [...labels, guidance(current)].filter(Boolean).join('\n'),
      elements: current.elements.map(e => ({ asset_id: e.asset_id, name: e.name, instructions: e.instructions })),
    }
  }

  /** The plan's guidance, its images numbered as Run sends them (after the user's). */
  function guidance(current: ResolutionPlan | null) {
    if (!current?.resolved_guidance) return ''
    return renderGuidance(current.resolved_guidance, current.selected_refs, userImages.value.length, sentRefs())
  }

  /** What Fluent's variant writer keeps to: each element's own instructions, no per-prompt guidance. */
  function fluentContext() {
    const current = writerPlan.value
    if (!current || !current.elements.length) return null
    return { elements: current.elements.map(e => ({ name: e.name, instructions: { fluent: e.instructions?.fluent || '' } })) }
  }

  /** The job's _elements: which elements it ran with, how each reached the output, and what it put on. */
  function jobElements(enhanceOn: boolean) {
    const p = prefs.value
    if (!p.attached.length) return null
    const current = plan.value
    const byId = new Map((current?.selected_refs ?? []).map(r => [refId(r), r]))
    const sent = opts.refsAllowed() ? checked.value.filter(k => byId.get(refId(k))?.file_path) : []
    const enabled = new Set(opts.toolLoras.value.filter(l => l.enabled).map(l => l.lora))
    return p.attached.map(a => {
      const refs = sent.filter(k => k.element_asset_id === a.asset_id)
        .map(k => ({ member_key: k.member_key, media_id: byId.get(refId(k))!.media_id, pinned: k.pinned }))
      const loras = p.loras.filter(l => l.element_asset_id === a.asset_id && !l.prior && !l.removed && enabled.has(l.path)).map(l => l.path)
      const carriers: string[] = []
      if (refs.length) carriers.push('refs')
      if (loras.length || current?.selected_loras.some(l => l.element_asset_id === a.asset_id && enabled.has(l.path))) carriers.push('lora')
      if (enhanceOn && writerPlan.value?.elements.some(e => e.asset_id === a.asset_id && (e.instructions?.enhance || '').trim())) carriers.push('prompt')
      // The user's unchecks travel with the output, so Remix leaves them unchecked.
      const unchecked = p.images.filter(c => c.element_asset_id === a.asset_id && c.state === 'off').map(c => c.key)
      return { asset_id: a.asset_id, revision_id: a.revision_id ?? null, carrier: carriers.join(',') || null, refs, loras, unchecked }
    })
  }

  /** For the tool's agent: what's attached, what each put on, and the instructions it follows. */
  function agentState() {
    const current = writerPlan.value
    if (!prefs.value.attached.length) return null
    return {
      guidance: guidance(current),
      warnings: current?.warnings || [],
      elements: prefs.value.attached.map(a => {
        const e = current?.elements.find(x => x.asset_id === a.asset_id)
        return {
          name: a.name,
          kind: a.kind,
          references: checked.value.filter(r => r.element_asset_id === a.asset_id).map(r => r.member_key),
          loras: current?.selected_loras.filter(l => l.element_asset_id === a.asset_id).map(l => l.lora_key) ?? [],
          instructions: e?.instructions ?? {},
        }
      }),
    }
  }

  // --- hops and Remix ------------------------------------------------------------------------------

  /** What a tool hop carries: the elements and the user's checks, not the LoRA rows. */
  function carried(): CarriedElements | null {
    const p = prefs.value
    return p.attached.length ? { attached: p.attached, images: p.images } : null
  }

  /**
   * Another shot's elements come in (hop, Remix). Elements that stay keep their LoRA rows as
   * this tool had them (weight, off, removed); rows of elements that leave go, unless the
   * incoming shot brings that LoRA as the user's (`incomingLoras`). Call it after the incoming
   * LoRA list and images are applied. It always picks again (once), even for the same inputs.
   */
  /** A hop or Remix is about to apply another shot's LoRA list; restore*() follows. */
  function beginRestore() { restoring = true }
  /** The handoff failed or finished without a restore: LoRA edits are the user's again. */
  /** A handoff is done (landed, failed or superseded): release its hold; the last one out picks. */
  function endRestore(hold: number) {
    if (!holds.release(hold)) return
    restoring = false
    wakeHoldWaiters()
    schedule(true, true)
  }

  /** A hop or Remix starts landing: resolve once, when every handoff has called endRestore(). */
  function holdForHandoff(): number {
    if (timer) { clearTimeout(timer); timer = null }
    planKey.value = null
    if (inflight) invalidate()
    return holds.take()
  }

  function restoreElements(attachedList: AttachedElement[], images: ImageChoice[], incomingLoras: string[] = []) {
    restoring = false
    const p = prefs.value
    const { list, keep } = restoredLoraRows(opts.toolLoras.value, p.loras, attachedList.map(a => a.asset_id), incomingLoras)
    setList(list)
    write({ attached: attachedList, images, loras: keep })
    // It picks again, even for the same inputs, once its handoff releases its hold.
    planKey.value = null
    if (inflight) invalidate()
    if (!holds.held()) schedule(true, true)
  }

  /** Arriving from a hop: the elements pick again for this tool and add their LoRAs if they fit. */
  function restoreCarried(value: CarriedElements | null | undefined, incomingLoras: string[] = []) {
    restoreElements(
      Array.isArray(value?.attached) ? value!.attached : [],
      Array.isArray(value?.images) ? value!.images : [],
      incomingLoras,
    )
  }

  /**
   * Remix: the image's elements come back on the tool with the user's checks and unchecks as
   * they were. The element's own picks are its to make again for the prompt (the same prompt
   * on the same tool gets the same plan back from the resolver's store).
   */
  function restoreLineage(entries: LineageElement[] | null | undefined, incomingLoras: string[] = []) {
    const list = (Array.isArray(entries) ? entries : []).filter(e => e && typeof e.asset_id === 'number')
    restoreElements(
      list.map(e => ({ asset_id: e.asset_id, revision_id: e.revision_id ?? null, name: e.name, kind: e.kind || '', media_id: null })),
      list.flatMap(e => [
        ...(e.refs || []).filter(r => r.member_key && r.pinned).map(r => ({ element_asset_id: e.asset_id, key: r.member_key, state: 'on' as const })),
        ...(e.unchecked || []).filter(k => typeof k === 'string' && k).map(k => ({ element_asset_id: e.asset_id, key: k, state: 'off' as const })),
      ]),
      incomingLoras,
    )
  }

  return {
    attached, plan, working, attach, detach, forLora, ownedLoraPaths,
    ensureResolved, resolveNow, closeSession, elementContext, fluentContext, jobElements, agentState,
    membersFor, isChecked, pickedBy, toggleImage, noticeFor, hasOverrides, resetChoices,
    elementImageCount, elementImages, elementMediaId, noteFor, carried, holdForHandoff, beginRestore, endRestore, restoreCarried, restoreLineage,
  }
}

export type ToolElements = ReturnType<typeof useToolElements>

export const TOOL_ELEMENTS_KEY: InjectionKey<ToolElements> = Symbol('toolElements')

export function provideToolElements(value: ToolElements) {
  provide(TOOL_ELEMENTS_KEY, value)
}

/** The tool's elements, for the element browsers and LoRA rows (null outside a tool). */
export function injectToolElements(): ToolElements | null {
  return inject(TOOL_ELEMENTS_KEY, null)
}
