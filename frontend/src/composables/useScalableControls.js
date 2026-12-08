/**
 * Controls: the props a Scalable Image's program declares, turned by hand.
 *
 * One draft per asset, shared by every surface that shows it (info panel,
 * slideshow, chat preview panel). Turning a control re-renders a preview and
 * saves nothing; saving commits one new version of the asset. The draft is a
 * workspace document, so it is still there after leaving and on other clients.
 * It belongs to the version it started from.
 *
 * Rendering is paced by what the program costs. A quick one redraws at full
 * preview size on every change. A slow one redraws small while a control
 * moves and sharpens once it rests; one that is slow at any size waits for
 * the rest.
 */
import { computed, reactive, ref, toValue, watch } from 'vue'
import axios from 'axios'
import { getApiBase } from '../apiConfig'
import { getScalableSource } from '../utils/scalableImage'
import {
  canvasBlob, fetchPrintEdits, isEditedPrint, loadImage as loadPicture, replayPrintEdits, saveEditedPrintVersion,
} from '../imageEditor/stack/printReplay'
import { SCREEN_LONG_SIDE } from '../utils/imageTiers'
import { makeStorageKey } from '../utils/storageKeys'
import { docKeyFor, isServerMode, onNamespaceChange, syncedStorage, writeDoc } from '../utils/workspaceStore'
import {
  DRAFT_EDGE, changedProps, controlChangeNote, controlSpecs, estimateTimes, paceFor, sameValue, savedProps, smallFirstAtRest,
} from '../components/scalable/controlSpecs'

export { controlSpecs }

// The sharp preview is as large as the picture is drawn: this size for most
// boxes, the app's screen size for a large display.
const FULL_EDGE = 1400
const REST_MS = 350
const KEEP_DELAY_MS = 400

// asset id -> draft
const drafts = reactive({})
// Versions (asset and media id) whose stored draft has been looked for.
// Cleared when the workspace reloads or another client changes one, so the
// next look reads it again.
const hydrated = new Set()
const hydrationKey = (assetId, mediaId) => `${assetId}/${mediaId}`
function forgetHydrated(assetId) {
  for (const key of hydrated) if (key.startsWith(`${assetId}/`)) hydrated.delete(key)
}
const hydrateTick = ref(0)
const savedListeners = new Set()

/** Hosts refresh what they show once a change becomes a version. */
export function onControlsSaved(listener) {
  savedListeners.add(listener)
  return () => savedListeners.delete(listener)
}

// Only an asset's version has controls, so a draft is always an asset's.
function assetKey(item) {
  return item?.asset_id ?? null
}
function mediaKey(item) {
  return item?.media_id ?? item?.id ?? null
}

async function loadImage(url) {
  const img = new Image()
  img.src = url
  try { await img.decode() } catch { /* shown anyway */ }
}

// ---- the stored draft ---------------------------------------------------------

const draftStorageKey = assetId => makeStorageKey('scalable', assetId, 'controls_draft')

function readStoredDraft(storageKey) {
  try {
    const raw = syncedStorage.getItem(storageKey)
    const data = raw ? JSON.parse(raw) : null
    return data && typeof data === 'object' && data.props && typeof data.props === 'object' ? data : null
  } catch {
    return null
  }
}

function keep(entry, assetId) {
  try {
    if (Object.keys(entry.values).length) {
      syncedStorage.setItem(
        draftStorageKey(assetId),
        JSON.stringify({ media_id: entry.mediaId, props: entry.values, palette: entry.palette }),
        { delayMs: KEEP_DELAY_MS },
      )
    } else {
      syncedStorage.removeItem(draftStorageKey(assetId))
    }
  } catch { /* the draft stays in this window */ }
}

// A saved draft is forgotten unless another version's draft has taken its place.
// Clears the stored draft that was saved. One another client has changed
// since, or one on another version, is somebody's newer work and stays.
function forgetStoredDraft(storageKey, mediaId, submitted) {
  const stored = readStoredDraft(storageKey)
  const same = stored && stored.media_id === mediaId
    && JSON.stringify([stored.props, stored.palette || null]) === JSON.stringify([submitted.props, submitted.palette || null])
  if (stored && !same) return
  try { syncedStorage.removeItem(storageKey) } catch { /* nothing kept */ }
}

if (typeof window !== 'undefined') {
  // Another client changed a draft: one shown here follows it; one not shown
  // is read again when it is.
  onNamespaceChange('kv', (key, value) => {
    const match = /^scalable_(\d+)_controls_draft$/.exec(key)
    if (!match) return
    const assetId = Number(match[1])
    forgetHydrated(assetId)
    const entry = drafts[assetId]
    if (entry && !entry.saving) {
      const next = value && typeof value === 'object' ? value : null
      if (next?.props && next.media_id === entry.mediaId && JSON.stringify(next.props) === JSON.stringify(entry.values)) {
        hydrated.add(hydrationKey(assetId, entry.mediaId))
      } else if (next?.props && next.media_id === entry.mediaId) {
        entry.values = { ...next.props }
        entry.palette = next.palette || null
        entry.comparing = false
        valuesChanged(entry)
        hydrated.add(hydrationKey(assetId, entry.mediaId))
      } else {
        discard(assetId)
      }
    }
    hydrateTick.value++
  })
  window.addEventListener('workspace-loaded', () => {
    hydrated.clear()
    hydrateTick.value++
  })
  // Asset ids belong to a profile: another profile's drafts are not these.
  window.addEventListener('profile-changed', () => {
    for (const key of Object.keys(drafts)) discard(key)
    library.clear()
    hydrated.clear()
    hydrateTick.value++
  })
}

// ---- pacing ------------------------------------------------------------------

function cancelJob(entry) {
  entry.job?.controller.abort()
}

function request(entry, edge) {
  if (entry.job) { entry.next = edge; return }
  void work(entry, edge)
}

const isLive = entry => drafts[entry.assetId] === entry

// What the draft changes, laid over the version's own props by the server.
const draftChanges = entry => changedProps(entry.specs, entry.base, { ...entry.base, ...entry.values })

// One render in flight; the latest request waits behind it and replaces any
// request already waiting.
async function work(entry, edge) {
  while (edge && isLive(entry)) {
    entry.next = null
    const controller = new AbortController()
    const serial = entry.serial
    const started = performance.now()
    entry.job = { id: ++entry.jobs, edge, serial, controller, expectedMs: entry.times[edge] ?? null }
    try {
      const response = await axios.post(
        `${getApiBase()}/media/${entry.mediaId}/scalable-preview`,
        { props: draftChanges(entry), long_edge: edge },
        { responseType: 'blob', signal: controller.signal },
      )
      const reported = Number(response.headers?.['x-render-ms'])
      // An edited print previews its base; its edits replay over it here.
      const picture = entry.edited && !controller.signal.aborted
        ? await replayOver(entry, response.data)
        : response.data
      entry.times[edge] = Math.round(entry.edited || !(reported > 0) ? performance.now() - started : reported)
      const url = URL.createObjectURL(picture)
      await loadImage(url)
      if (controller.signal.aborted || !isLive(entry)) {
        // Cancelled, or the draft let go, while the frame decoded.
        URL.revokeObjectURL(url)
      } else {
        const previous = entry.previewUrl
        entry.previewUrl = url
        entry.shownEdge = edge
        entry.shownSerial = serial
        entry.error = ''
        if (previous) setTimeout(() => URL.revokeObjectURL(previous), 1000)
      }
    } catch (error) {
      // Dropped here, or replaced by a newer request on the server (409).
      if (!axios.isCancel(error) && error?.response?.status !== 409) entry.error = await errorDetail(error)
    }
    entry.job = null
    edge = entry.next
    // A small frame of the values now on screen, and the control at rest: sharpen.
    if (!edge && !entry.error && !entry.restTimer && entry.shownSerial === entry.serial && entry.shownEdge < entry.fullEdge) edge = entry.fullEdge
  }
}

async function replayOver(entry, blob) {
  const record = await fetchPrintEdits(entry.mediaId)
  const baseUrl = URL.createObjectURL(blob)
  try {
    return await canvasBlob(await replayPrintEdits(record, await loadPicture(baseUrl)))
  } finally {
    URL.revokeObjectURL(baseUrl)
  }
}

// A blob response carries its error as JSON text.
async function errorDetail(error) {
  const data = error?.response?.data
  try {
    if (data instanceof Blob) return JSON.parse(await data.text())?.detail || 'Could not render'
  } catch { /* not JSON */ }
  return (typeof data?.detail === 'string' && data.detail) || 'Could not render'
}

function rested(entry) {
  entry.restTimer = null
  if (entry.job) {
    // A render of the values now set is in flight: a small one is sharpened
    // when it lands. One of earlier values: the current ones go next.
    if (entry.job.serial === entry.serial) return
    entry.next = entry.fullEdge
    return
  }
  const smallFirst = smallFirstAtRest(entry.times, entry.fullEdge, entry.shownSerial === entry.serial)
  request(entry, smallFirst ? DRAFT_EDGE : entry.fullEdge)
}

function valuesChanged(entry) {
  entry.serial++
  clearTimeout(entry.restTimer)
  entry.restTimer = null
  if (!Object.keys(entry.values).length) { cancelJob(entry); return }
  const mode = paceFor(entry.times, entry.fullEdge)
  if (mode === 'live') { request(entry, entry.fullEdge); return }
  // A slow full-size render in flight is for values already gone.
  if (entry.job?.edge !== DRAFT_EDGE) cancelJob(entry)
  if (mode === 'draft') request(entry, DRAFT_EDGE)
  entry.restTimer = setTimeout(() => rested(entry), REST_MS)
}

function newDraft(assetId, mediaId, specs, base, renderCost, fullEdge = FULL_EDGE, edited = false) {
  return {
    assetId, specs, fullEdge, edited,
    // Undo: earlier and later states of the draft, as { values, palette }.
    past: [], future: [], lastKey: null, lastAt: 0,
    mediaId, base, values: {}, previewUrl: null, shownEdge: 0, shownSerial: -1, serial: 0,
    job: null, jobs: 0, next: null, restTimer: null,
    // What a preview cost, by long edge. The version's own render seeds it,
    // so a slow program is known before the first turn.
    times: estimateTimes(renderCost, [DRAFT_EDGE, FULL_EDGE, SCREEN_LONG_SIDE]),
    // While saving: the request, which a second save joins.
    comparing: false, saving: false, saveRequest: null, error: '',
    // The browsed palette last put on the colors: { name, colors }.
    palette: null,
  }
}

function discard(assetId) {
  const entry = drafts[assetId]
  if (!entry) return
  cancelJob(entry)
  clearTimeout(entry.restTimer)
  if (entry.previewUrl) URL.revokeObjectURL(entry.previewUrl)
  delete drafts[assetId]
}

export function useScalableControls(itemSource) {
  const item = computed(() => toValue(itemSource))
  const source = computed(() => getScalableSource(item.value))
  const specs = computed(() => controlSpecs(item.value))
  const saved = computed(() => savedProps(specs.value, source.value?.props))
  const palettes = computed(() => source.value?.palettes || [])
  const assetId = computed(() => assetKey(item.value))
  // Edited in the image editor: a change re-renders the print and replays the edits.
  const edited = computed(() => isEditedPrint(item.value))

  // A draft belongs to the version it started from.
  const draft = computed(() => {
    const entry = drafts[assetId.value]
    return entry && entry.mediaId === mediaKey(item.value) ? entry : null
  })
  const values = computed(() => ({ ...saved.value, ...(draft.value?.values || {}) }))
  const changedNames = computed(() => specs.value
    .filter(spec => !sameValue(saved.value[spec.name], values.value[spec.name]))
    .map(spec => spec.name))
  const dirty = computed(() => changedNames.value.length > 0)
  const changes = computed(() => changedProps(specs.value, saved.value, values.value))
  const previewUrl = computed(() => (draft.value && dirty.value ? draft.value.previewUrl : null))
  const rendering = computed(() => !!draft.value?.job)
  const comparing = computed(() => !!draft.value?.comparing && dirty.value)
  // A save of this asset is on its way: the controls hold still until it lands.
  const saving = computed(() => !!drafts[assetId.value]?.saving)
  const error = computed(() => (dirty.value ? draft.value?.error || '' : ''))
  // A palette picked from the browser is named in the note like the image's
  // own. The saved version remembers its own.
  const applied = computed(() => draft.value?.palette || source.value?.palette || null)
  const note = computed(() => controlChangeNote(specs.value, saved.value, values.value, applied.value?.name ? [...palettes.value, applied.value] : palettes.value))

  function ensureDraft() {
    const key = assetId.value
    const mediaId = mediaKey(item.value)
    if (!drafts[key] || drafts[key].mediaId !== mediaId) {
      discard(key)
      drafts[key] = newDraft(key, mediaId, specs.value, { ...saved.value }, source.value?.render_cost, boxEdges[key], edited.value)
    }
    return drafts[key]
  }

  // A draft left behind earlier comes back with the image.
  watch(() => [assetId.value, mediaKey(item.value), specs.value.length, hydrateTick.value], ([key, mediaId, count]) => {
    if (key == null || !count || hydrated.has(hydrationKey(key, mediaId)) || drafts[key]) return
    const data = readStoredDraft(draftStorageKey(key))
    hydrated.add(hydrationKey(key, mediaId))
    if (!data || data.media_id !== mediaId) return
    const entry = ensureDraft()
    entry.values = { ...data.props }
    entry.palette = data.palette || null
    valuesChanged(entry)
  }, { immediate: true })

  function touched(entry) {
    entry.comparing = false
    valuesChanged(entry)
    keep(entry, assetId.value)
  }

  const snapshot = entry => ({ values: { ...entry.values }, palette: entry.palette })
  // One step back per change. A slider dragged, or a word typed, is one step.
  function remember(entry, key = null) {
    const now = Date.now()
    const same = key != null && key === entry.lastKey && now - entry.lastAt < 800
    entry.lastKey = key
    entry.lastAt = now
    if (same) return
    entry.past.push(snapshot(entry))
    if (entry.past.length > 100) entry.past.shift()
    entry.future = []
  }
  function step(from, to) {
    const entry = draft.value
    if (saving.value || !entry?.[from].length) return
    entry[to].push(snapshot(entry))
    const state = entry[from].pop()
    entry.values = state.values
    entry.palette = state.palette
    entry.lastKey = null
    touched(entry)
  }
  const undo = () => step('past', 'future')
  const redo = () => step('future', 'past')
  const canUndo = computed(() => !!draft.value?.past.length)
  const canRedo = computed(() => !!draft.value?.future.length)

  function put(entry, name, value) {
    if (sameValue(saved.value[name], value)) delete entry.values[name]
    else entry.values[name] = value
  }

  function set(name, value) {
    if (saving.value) return
    const entry = ensureDraft()
    remember(entry, name)
    put(entry, name, value)
    touched(entry)
  }

  /** Several controls at once (a palette): one change, one render. */
  function setMany(changesToMake, { palette = null } = {}) {
    if (saving.value) return
    const entry = ensureDraft()
    remember(entry)
    entry.palette = palette
    for (const [name, value] of Object.entries(changesToMake)) put(entry, name, value)
    touched(entry)
  }

  function reset(names) {
    const entry = draft.value
    if (!entry || saving.value) return
    remember(entry)
    if (names == null) entry.values = {}
    else for (const name of [].concat(names)) delete entry.values[name]
    touched(entry)
  }

  function compare(on) {
    if (draft.value) draft.value.comparing = on == null ? !draft.value.comparing : !!on
  }

  /**
   * Keep the change: a new version of the asset, or a new asset. From the chat
   * preview panel, `chatId` puts the version in that conversation. A save
   * asked for while one is on its way gets that one's answer.
   */
  function save({ asNew = false, chatId = null } = {}) {
    const entry = draft.value
    if (entry?.saving) return entry.saveRequest
    if (!entry || !dirty.value) return Promise.resolve(null)
    const key = assetId.value
    const storageKey = draftStorageKey(key)
    const submitted = { props: { ...entry.values }, palette: entry.palette }
    const body = {
      props: changes.value,
      note: note.value,
      as_new_asset: asNew,
      palette: entry.palette,
      chat_id: chatId,
    }
    entry.saving = true
    entry.saveRequest = (async () => {
      try {
        const data = entry.edited
          ? await saveEditedPrintVersion(entry.mediaId, { props: body.props, palette: body.palette, note: body.note, chatId })
          : (await axios.post(`${getApiBase()}/media/${entry.mediaId}/scalable-revision`, body)).data
        // Only this draft is done; one started since on another version stays.
        if (drafts[key] === entry) discard(key)
        forgetStoredDraft(storageKey, entry.mediaId, submitted)
        for (const listener of savedListeners) listener({ ...data, as_new_asset: asNew, from_asset_id: key })
        return data
      } finally {
        entry.saving = false
        entry.saveRequest = null
      }
    })()
    return entry.saveRequest
  }

  return {
    source, specs, saved, values, palettes, applied, changedNames, changes, dirty, previewUrl, rendering, comparing, saving,
    error, note, edited, set, setMany, reset, compare, save, undo, redo, canUndo, canRedo,
  }
}

function liveDraft(item) {
  const entry = drafts[assetKey(item)]
  return entry && entry.mediaId === mediaKey(item) && Object.keys(entry.values).length ? entry : null
}

/**
 * How large the picture is drawn, in device pixels on its long edge, from the
 * surface that draws it. The sharp preview follows it.
 */
const boxEdges = {}
export function setControlsBox(item, devicePx) {
  const key = assetKey(item)
  if (key == null || !devicePx) return
  const edge = devicePx > FULL_EDGE * 1.15 ? SCREEN_LONG_SIDE : FULL_EDGE
  boxEdges[key] = edge
  if (drafts[key]) drafts[key].fullEdge = edge
}

/** The unsaved preview for an item, for the surface that draws the picture. */
export function controlsPreviewUrl(item) {
  return liveDraft(item)?.previewUrl || null
}

/**
 * What the surface drawing the picture needs to know about a render in
 * flight: nothing while it is quick, otherwise how long it should take.
 */
export function controlsRenderJob(item) {
  const job = liveDraft(item)?.job
  return job ? { id: job.id, expectedMs: job.expectedMs } : null
}

/** Whether the host should show its before/after wipe for this item. */
export function controlsComparing(item) {
  const entry = liveDraft(item)
  return !!entry?.comparing && !!entry.previewUrl
}
export function stopControlsCompare(item) {
  const entry = liveDraft(item)
  if (entry) entry.comparing = false
}

// ---- kept palettes -------------------------------------------------------------

const keptStorageKey = () => makeStorageKey('scalable', 'palettes_kept')

/** Colors the person kept from any image, newest first: [{ id, colors }]. */
export function readKeptPalettes() {
  try {
    const raw = syncedStorage.getItem(keptStorageKey())
    const list = raw ? JSON.parse(raw) : []
    return Array.isArray(list) ? list.filter(row => row && Array.isArray(row.colors)) : []
  } catch {
    return []
  }
}

function writeKeptPalettes(list) {
  const fullKey = keptStorageKey()
  // Stored as the list itself, not as text, on the server.
  const docKey = isServerMode() ? docKeyFor(fullKey) : null
  if (docKey) writeDoc('kv', docKey, list)
  else syncedStorage.setItem(fullKey, JSON.stringify(list))
}

export function keepPalette(colors) {
  const key = colors.map(color => String(color).toLowerCase()).sort().join()
  const rest = readKeptPalettes().filter(row => row.colors.map(color => String(color).toLowerCase()).sort().join() !== key)
  const id = `${Date.now().toString(36)}${Math.random().toString(36).slice(2, 6)}`
  const list = [{ id, colors: [...colors] }, ...rest]
  writeKeptPalettes(list)
  return list
}

export function removeKeptPalette(id) {
  const list = readKeptPalettes().filter(row => row.id !== id)
  writeKeptPalettes(list)
  return list
}

// ---- the palette library ---------------------------------------------------------

const library = new Map()
/** Palettes of exactly `count` colors from the installed stimpacks. */
export function libraryPalettes(count) {
  if (!library.has(count)) {
    const loading = axios.get(`${getApiBase()}/palettes/library`, { params: { colors: count } })
      .then(({ data }) => (Array.isArray(data?.palettes) ? data.palettes.filter(row => Array.isArray(row?.colors)) : []))
    loading.catch(() => library.delete(count))
    library.set(count, loading)
  }
  return library.get(count)
}
