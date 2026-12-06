import type { QueuedMessage } from '../composables/useChatLiveState'

export interface RecalledStashEntry {
  id: string
  text: string
  attachments: any[]
  selected_media_ids: number[]
  artifact_context: Record<string, any> | null
  mode: 'queue' | 'steer'
  steering: boolean
  /**
   * True while the DELETE?recall=1 request for this recalled item is in flight
   * (write-ahead journal). Confirmed entries (false) are restored once the
   * originating profile's workspace can persist drafts; pending entries wait
   * for a definitive server outcome (WS ``recalled_id`` or ``item_states``).
   */
  pendingDelete?: boolean
  /** Client-generated token identifying the specific recall attempt. */
  recallToken?: string
}

export interface ServerQueueItemState {
  state: string
  recall_token?: string | null
}

type StashStorage = Pick<Storage, 'getItem' | 'setItem' | 'removeItem'>

export interface ConsumeRecalledOptions {
  /** Authoritative server states keyed by queue item id (reconciles pendingDelete entries). */
  itemStates?: Record<string, ServerQueueItemState>
  storage?: StashStorage
}

interface RuntimeRecallState {
  inFlight: Set<string>
  restored: Set<string>
}

// Keyed by storage instance so all mounted ChatViews in a browser tab (full chat + dock)
// share in-flight ownership and single-restore deduplication via window.localStorage,
// while isolated memoryStorage instances in unit tests stay independent.
const runtimeByStorage = new WeakMap<object, RuntimeRecallState>()

function defaultStorage(): StashStorage | null {
  return typeof localStorage !== 'undefined' ? localStorage : null
}

function runtimeFor(storage: StashStorage): RuntimeRecallState {
  let state = runtimeByStorage.get(storage)
  if (!state) {
    state = { inFlight: new Set<string>(), restored: new Set<string>() }
    runtimeByStorage.set(storage, state)
  }
  return state
}

function entryKey(draftKey: string, id: string): string {
  return `${draftKey}:${id}`
}

function stashKey(draftKey: string): string {
  return `${draftKey}_recalled`
}

function readEntries(draftKey: string, storage: Pick<Storage, 'getItem'>): RecalledStashEntry[] {
  try {
    const raw = storage.getItem(stashKey(draftKey))
    if (!raw) return []
    const parsed = JSON.parse(raw)
    if (!Array.isArray(parsed)) return []
    return parsed.filter(item => item && typeof item === 'object' && typeof item.id === 'string')
  } catch {
    return []
  }
}

function writeEntries(
  draftKey: string,
  entries: RecalledStashEntry[],
  storage: Pick<Storage, 'setItem' | 'removeItem'>,
): void {
  try {
    const key = stashKey(draftKey)
    if (entries.length === 0) storage.removeItem(key)
    else storage.setItem(key, JSON.stringify(entries))
  } catch { /* Best-effort recovery across navigation/reload. */ }
}

function tokenMatches(entryToken: string | undefined, serverToken: string | null | undefined): boolean {
  if (!entryToken || !serverToken) return true
  return entryToken === serverToken
}

/**
 * Claim tab-wide in-flight ownership for recalling ``(draftKey, id)``.
 * Returns false if another view in this tab is already recalling the same item.
 */
export function beginInFlightRecall(
  draftKey: string,
  id: string,
  storage: StashStorage | null = defaultStorage(),
): boolean {
  if (!draftKey || !id || !storage) return true
  const key = entryKey(draftKey, id)
  const runtime = runtimeFor(storage)
  if (runtime.inFlight.has(key)) return false
  runtime.inFlight.add(key)
  return true
}

/** Release tab-wide in-flight ownership for ``(draftKey, id)``. */
export function endInFlightRecall(
  draftKey: string,
  id: string,
  storage: StashStorage | null = defaultStorage(),
): void {
  if (!draftKey || !id || !storage) return
  runtimeFor(storage).inFlight.delete(entryKey(draftKey, id))
}

/**
 * Atomically claim restoration of ``(draftKey, id)`` into the shared draft and
 * clear its stash entry. Returns false if another view in this tab already
 * merged this recall into the draft.
 */
export function claimRecallForRestore(
  draftKey: string,
  id: string,
  storage: StashStorage | null = defaultStorage(),
): boolean {
  if (!draftKey || !id) return false
  if (!storage) return true
  const key = entryKey(draftKey, id)
  const runtime = runtimeFor(storage)
  if (runtime.restored.has(key)) return false
  runtime.restored.add(key)
  removeRecalledStashById(draftKey, id, storage)
  return true
}

/**
 * IDs of unresolved ``pendingDelete`` recall journal entries for ``draftKey``
 * that are not currently in flight in this tab.
 */
export function pendingRecallIds(
  draftKey: string,
  storage: StashStorage | null = defaultStorage(),
): string[] {
  if (!draftKey || !storage) return []
  const runtime = runtimeFor(storage)
  return readEntries(draftKey, storage)
    .filter(entry => entry.pendingDelete && !runtime.inFlight.has(entryKey(draftKey, entry.id)))
    .map(entry => entry.id)
}

/** Existing recall token for a pendingDelete journal entry so retries keep the same identity. */
export function getPendingRecallToken(
  draftKey: string,
  id: string,
  storage: StashStorage | null = defaultStorage(),
): string | undefined {
  if (!draftKey || !id || !storage) return undefined
  const entry = readEntries(draftKey, storage).find(e => e.id === id && e.pendingDelete)
  return entry?.recallToken
}

export function upsertRecalledStash(
  draftKey: string,
  item: QueuedMessage,
  options: { pendingDelete?: boolean; recallToken?: string; storage?: StashStorage } = {},
): void {
  const storage = options.storage ?? defaultStorage()
  if (!draftKey || !item?.id || !storage) return
  const list = readEntries(draftKey, storage)
  const idx = list.findIndex(e => e.id === item.id)
  const existingToken = idx >= 0 ? list[idx].recallToken : undefined
  const next: RecalledStashEntry = {
    id: item.id,
    text: item.text || '',
    attachments: Array.isArray(item.attachments) ? item.attachments : [],
    selected_media_ids: Array.isArray(item.selected_media_ids) ? item.selected_media_ids : [],
    artifact_context: item.artifact_context ?? null,
    mode: item.mode || 'queue',
    steering: Boolean(item.steering),
    pendingDelete: Boolean(options.pendingDelete),
    ...(options.recallToken || existingToken ? { recallToken: options.recallToken ?? existingToken } : {}),
  }
  if (idx >= 0) list[idx] = next
  else list.push(next)
  writeEntries(draftKey, list, storage)
}

export function removeRecalledStashById(
  draftKey: string,
  id: string,
  storage: StashStorage | null = defaultStorage(),
): void {
  if (!draftKey || !id || !storage) return
  const list = readEntries(draftKey, storage)
  const filtered = list.filter(e => e.id !== id)
  if (filtered.length !== list.length) writeEntries(draftKey, filtered, storage)
}

/**
 * Promote a ``pendingDelete`` entry to confirmed when a WebSocket
 * ``chat_queue_updated`` event reports that ``id`` was recalled on the server.
 * Skips entries currently owned by an in-flight recall in this tab.
 */
export function confirmRecalledId(
  draftKey: string,
  id: string,
  recallToken?: string | null,
  storage: StashStorage | null = defaultStorage(),
): boolean {
  if (!draftKey || !id || !storage) return false
  const key = entryKey(draftKey, id)
  const runtime = runtimeFor(storage)
  if (runtime.inFlight.has(key) || runtime.restored.has(key)) return false

  const list = readEntries(draftKey, storage)
  const idx = list.findIndex(e => e.id === id)
  if (idx < 0) return false
  const entry = list[idx]
  if (!entry.pendingDelete) return true

  if (!tokenMatches(entry.recallToken, recallToken)) {
    // Recalled by a different client/attempt; discard our stale pending journal.
    list.splice(idx, 1)
    writeEntries(draftKey, list, storage)
    return false
  }

  list[idx] = { ...entry, pendingDelete: false }
  writeEntries(draftKey, list, storage)
  return true
}

/**
 * Reconcile ``pendingDelete`` entries against authoritative server ``item_states``
 * without consuming into the composer yet (safe to call before workspace hydration).
 */
export function reconcilePendingRecalls(
  draftKey: string,
  itemStates: Record<string, ServerQueueItemState> | undefined,
  storage: StashStorage | null = defaultStorage(),
): void {
  if (!draftKey || !storage || !itemStates) return
  const list = readEntries(draftKey, storage)
  if (list.length === 0) return

  const runtime = runtimeFor(storage)
  let changed = false
  const next: RecalledStashEntry[] = []

  for (const entry of list) {
    const key = entryKey(draftKey, entry.id)
    if (runtime.restored.has(key)) {
      changed = true
      continue
    }
    if (!entry.pendingDelete || runtime.inFlight.has(key)) {
      next.push(entry)
      continue
    }
    const outcome = itemStates[entry.id]
    if (!outcome) {
      next.push(entry)
      continue
    }
    if (outcome.state === 'queued' || outcome.state === 'held') {
      // Still queued on the server (an interrupted DELETE?recall=1 may still be committing).
      next.push(entry)
      continue
    }
    if (outcome.state === 'recalled' && tokenMatches(entry.recallToken, outcome.recall_token)) {
      next.push({ ...entry, pendingDelete: false })
      changed = true
      continue
    }
    // Terminal non-recall outcome (sent, consumed, dropped, missing, or another client's recall).
    changed = true
  }

  if (changed) writeEntries(draftKey, next, storage)
}

export function consumeRecalledStash(
  draftKey: string,
  options: ConsumeRecalledOptions = {},
): QueuedMessage[] {
  const storage = options.storage ?? defaultStorage()
  if (!draftKey || !storage) return []
  if (options.itemStates) {
    reconcilePendingRecalls(draftKey, options.itemStates, storage)
  }
  const list = readEntries(draftKey, storage)
  if (list.length === 0) return []

  const runtime = runtimeFor(storage)
  const restore: QueuedMessage[] = []
  const keep: RecalledStashEntry[] = []

  for (const entry of list) {
    const key = entryKey(draftKey, entry.id)
    if (runtime.restored.has(key)) {
      continue
    }
    if (!entry.pendingDelete) {
      runtime.restored.add(key)
      restore.push(entry)
      continue
    }
    keep.push(entry)
  }

  if (keep.length !== list.length) {
    writeEntries(draftKey, keep, storage)
  }
  return restore
}
