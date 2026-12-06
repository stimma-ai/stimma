/**
 * Pure surgical media cache utilities and coordinator (Item 10).
 *
 * Bridges two client cache layers via dependency injection:
 * 1. Electron's local proxy disk cache (`electron/src/mediaCache.ts`) via IPC.
 * 2. Browser Cache Storage (`stimma-media-cache-v1`) populated by
 *    `/media-cache-sw.js` for web/mobile clients over LAN/WAN/cellular.
 *
 * Online permanent deletion:
 *   WS permanent-deletion events carry `file_hashes` (and `file_hash` when
 *   singular), `deletion_epoch`, and `db_guid`. Connected clients immediately
 *   evict those hashes from both cache layers, clear `<temp>/stimma-drag/`,
 *   and advance `last_seen_deletion_epoch`.
 *
 * Offline reconnect reconciliation:
 *   On WS connect/scope confirmation or profile bootstrap, compare
 *   `server.deletion_epoch` against `localStorage['stimma:deletion_epoch:<dbGuid>']`.
 *   - If equal: zero extra HTTP requests.
 *   - If different: gather locally cached `file_hash`es for `dbGuid` and POST
 *     them in 1,000-hash chunks to `POST /api/db/{db_guid}/cache/check-live`.
 *     Evict any hash absent from `live`, clear `<temp>/stimma-drag/` if any
 *     hashes were evicted, and persist the returned `deletion_epoch`.
 */

export const MEDIA_CACHE_NAME = 'stimma-media-cache-v1'
export const CHECK_LIVE_CHUNK_SIZE = 1000

const EPOCH_STORAGE_PREFIX = 'stimma:deletion_epoch:'
const SAFE_SEGMENT_RE = /^[a-zA-Z0-9_-]{1,128}$/
const THUMB_PATH_RE = /^\/api\/db\/([^/]+)\/thumbnail\/([^/]+)$/
const BY_HASH_PATH_RE =
  /^\/api\/db\/([^/]+)\/media\/by-hash\/([^/]+)\/(?:variant\/[^/]+|file|playback(?:\/.*)?|mse-loop(?:\/.*)?)$/

export interface ParsedMediaUrl {
  dbGuid: string
  fileHash: string
}

export interface PermanentDeletionEventPayload {
  db_guid?: string
  file_hash?: string
  file_hashes?: string[]
  media_id?: number
  media_ids?: number[]
  deletion_epoch?: number
}

export interface ReconcileResult {
  checked: number
  evicted: number
  requests: number
}

export interface StorageLike {
  getItem(key: string): string | null
  setItem(key: string, value: string): void
}

export interface CacheLike {
  keys(): Promise<readonly { url: string }[]>
  delete(request: { url: string } | string): Promise<boolean>
}

export interface CacheStorageLike {
  open(cacheName: string): Promise<CacheLike>
  delete(cacheName: string): Promise<boolean>
}

/**
 * Remote desktop mode populates `<temp>/stimma-drag/` strictly on demand
 * (when the user initiates a drag or explicit open/reveal), never eagerly
 * while browsing slides.
 */
export function shouldPrewarmDragSnapshot(desktopActive: boolean, remoteActive: boolean): boolean {
  return desktopActive && !remoteActive
}

/**
 * Parse a `file_hash`-keyed media/thumbnail URL into `{ dbGuid, fileHash }`,
 * or return null for non-hash-keyed URLs.
 */
export function parseMediaCacheUrl(rawUrl: string): ParsedMediaUrl | null {
  if (typeof rawUrl !== 'string' || !rawUrl) return null
  let parsed: URL
  try {
    parsed = new URL(rawUrl, 'http://127.0.0.1')
  } catch {
    return null
  }
  const match = THUMB_PATH_RE.exec(parsed.pathname) ?? BY_HASH_PATH_RE.exec(parsed.pathname)
  if (!match) return null
  let dbGuid: string
  let fileHash: string
  try {
    dbGuid = decodeURIComponent(match[1])
    fileHash = decodeURIComponent(match[2])
  } catch {
    return null
  }
  if (!SAFE_SEGMENT_RE.test(dbGuid) || !SAFE_SEGMENT_RE.test(fileHash)) return null
  return { dbGuid, fileHash }
}

export function defaultStorage(): StorageLike | null {
  try {
    return typeof localStorage !== 'undefined' ? localStorage : null
  } catch {
    return null
  }
}

export function defaultCacheStorage(): CacheStorageLike | null {
  try {
    return typeof caches !== 'undefined' ? (caches as unknown as CacheStorageLike) : null
  } catch {
    return null
  }
}

export function getLastSeenDeletionEpoch(
  dbGuid: string,
  storage: StorageLike | null = defaultStorage(),
): number | null {
  if (!storage || !dbGuid) return null
  try {
    const raw = storage.getItem(`${EPOCH_STORAGE_PREFIX}${dbGuid}`)
    if (raw === null) return null
    const parsed = Number.parseInt(raw, 10)
    return Number.isInteger(parsed) && parsed >= 0 ? parsed : null
  } catch {
    return null
  }
}

export function setLastSeenDeletionEpoch(
  dbGuid: string,
  epoch: number,
  storage: StorageLike | null = defaultStorage(),
): void {
  if (!storage || !dbGuid || !Number.isInteger(epoch) || epoch < 0) return
  try {
    storage.setItem(`${EPOCH_STORAGE_PREFIX}${dbGuid}`, String(epoch))
  } catch {
    // Ignore storage quota / private-browsing failures.
  }
}

export async function listBrowserCachedHashes(
  dbGuid: string,
  cacheStorage: CacheStorageLike | null = defaultCacheStorage(),
): Promise<string[]> {
  if (!cacheStorage || !dbGuid) return []
  try {
    const cache = await cacheStorage.open(MEDIA_CACHE_NAME)
    const keys = await cache.keys()
    const hashes = new Set<string>()
    for (const req of keys) {
      const parsed = parseMediaCacheUrl(req.url)
      if (parsed && parsed.dbGuid === dbGuid) {
        hashes.add(parsed.fileHash)
      }
    }
    return [...hashes]
  } catch {
    return []
  }
}

export interface ProfilePinState {
  dbGuid: string
  hasPin: boolean
}

export type SwMessageSender = (
  payload: Record<string, unknown>,
) => Promise<{ ok?: boolean; deleted?: number } | null>

const SW_MESSAGE_TIMEOUT_MS = 2000

export function sendServiceWorkerMessage(
  payload: Record<string, unknown>,
  timeoutMs: number = SW_MESSAGE_TIMEOUT_MS,
): Promise<{ ok?: boolean; deleted?: number } | null> {
  try {
    if (
      typeof navigator === 'undefined' ||
      !navigator.serviceWorker?.controller ||
      typeof MessageChannel === 'undefined'
    ) {
      return Promise.resolve(null)
    }
    const controller = navigator.serviceWorker.controller
    return new Promise((resolve) => {
      const channel = new MessageChannel()
      let settled = false
      const finish = (value: { ok?: boolean; deleted?: number } | null) => {
        if (settled) return
        settled = true
        clearTimeout(timer)
        channel.port1.onmessage = null
        resolve(value)
      }
      const timer = setTimeout(() => finish(null), timeoutMs)
      channel.port1.onmessage = (event) => {
        finish((event.data as { ok?: boolean; deleted?: number }) ?? null)
      }
      try {
        controller.postMessage(payload, [channel.port2])
      } catch {
        finish(null)
      }
    })
  } catch {
    return Promise.resolve(null)
  }
}

export async function evictBrowserCacheHashes(
  dbGuid: string,
  hashes: Iterable<string>,
  cacheStorage: CacheStorageLike | null = defaultCacheStorage(),
  sendSwMessage: SwMessageSender | null =
    cacheStorage === defaultCacheStorage() ? sendServiceWorkerMessage : null,
): Promise<number> {
  if (!dbGuid) return 0
  const targets = new Set<string>()
  for (const h of hashes) {
    if (typeof h === 'string' && h.length > 0) targets.add(h)
  }
  if (targets.size === 0) return 0

  if (sendSwMessage) {
    const reply = await sendSwMessage({
      type: 'EVICT_HASHES',
      dbGuid,
      hashes: [...targets],
    })
    if (reply?.ok) {
      return typeof reply.deleted === 'number' ? reply.deleted : 0
    }
  }

  if (!cacheStorage) return 0
  try {
    const cache = await cacheStorage.open(MEDIA_CACHE_NAME)
    const keys = await cache.keys()
    let deleted = 0
    for (const req of keys) {
      const parsed = parseMediaCacheUrl(req.url)
      if (parsed && parsed.dbGuid === dbGuid && targets.has(parsed.fileHash)) {
        const ok = await cache.delete(req)
        if (ok) deleted += 1
      }
    }
    return deleted
  } catch {
    return 0
  }
}

export async function clearBrowserMediaCache(
  dbGuid?: string,
  cacheStorage: CacheStorageLike | null = defaultCacheStorage(),
  sendSwMessage: SwMessageSender | null =
    cacheStorage === defaultCacheStorage() ? sendServiceWorkerMessage : null,
): Promise<void> {
  if (sendSwMessage) {
    const reply = await sendSwMessage(
      dbGuid ? { type: 'CLEAR_DB_GUID', dbGuid } : { type: 'CLEAR_ALL' },
    )
    if (reply?.ok) return
  }

  if (!cacheStorage) return
  try {
    if (!dbGuid) {
      await cacheStorage.delete(MEDIA_CACHE_NAME)
      return
    }
    const cache = await cacheStorage.open(MEDIA_CACHE_NAME)
    const keys = await cache.keys()
    for (const req of keys) {
      const parsed = parseMediaCacheUrl(req.url)
      if (parsed && parsed.dbGuid === dbGuid) {
        await cache.delete(req)
      }
    }
  } catch {
    // Best-effort cleanup.
  }
}

export async function syncBrowserMediaCacheProfileStates(
  states: ReadonlyArray<ProfilePinState>,
  cacheStorage: CacheStorageLike | null = defaultCacheStorage(),
  sendSwMessage: SwMessageSender | null =
    cacheStorage === defaultCacheStorage() ? sendServiceWorkerMessage : null,
): Promise<void> {
  const valid = states.filter(
    (s): s is ProfilePinState =>
      Boolean(s) && typeof s.dbGuid === 'string' && s.dbGuid.length > 0 && typeof s.hasPin === 'boolean',
  )
  if (valid.length === 0) return

  if (sendSwMessage) {
    const reply = await sendSwMessage({ type: 'SYNC_PROFILE_STATES', states: valid })
    if (reply?.ok) return
  }

  for (const state of valid) {
    if (state.hasPin) {
      await clearBrowserMediaCache(state.dbGuid, cacheStorage, null)
    }
  }
}

export async function invalidateBrowserMediaCachePendingWrites(
  dbGuid: string,
  sendSwMessage: SwMessageSender | null = sendServiceWorkerMessage,
): Promise<boolean> {
  if (!dbGuid || !sendSwMessage) return true
  if (
    sendSwMessage === sendServiceWorkerMessage &&
    (typeof navigator === 'undefined' ||
      !navigator.serviceWorker?.controller ||
      typeof MessageChannel === 'undefined')
  ) {
    // No active service worker controller exists in this environment (e.g., Electron
    // or a browser tab without the media-cache SW registered).
    return true
  }
  const reply = await sendSwMessage({ type: 'INVALIDATE_PENDING_WRITES', dbGuid }).catch(() => null)
  return Boolean(reply?.ok)
}

export interface MediaCacheCoordinatorDeps {
  isDesktop: () => boolean
  getApiBase: () => string
  getCurrentDbGuid: () => string | null
  getCurrentProfileId: () => string | null
  getCachedPin: (profileId: string | null) => string | null
  listDesktopHashes: (dbGuid: string) => Promise<string[]>
  evictDesktopHashes: (dbGuid: string, hashes: string[]) => Promise<number>
  invalidateDesktopWrites?: (dbGuid: string) => Promise<void>
  clearDesktopCache?: (dbGuid?: string) => Promise<void>
  syncDesktopProfileStates?: (states: ProfilePinState[]) => Promise<void>
  clearDesktopDragCache: (mediaIds?: Iterable<number>) => Promise<void>
  /** In-memory decoded images (utils/decodedImageCache): evict by hash. */
  evictMemoryHashes?: (hashes: string[]) => void
  /** In-memory decoded images: drop everything. */
  clearMemoryCache?: () => void
  storage: () => StorageLike | null
  cacheStorage: () => CacheStorageLike | null
  sendSwMessage?: SwMessageSender | null
  fetchImpl: typeof fetch
  chunkSize?: number
}

const MAX_RECONCILE_ATTEMPTS = 3

export function createMediaCacheCoordinator(deps: MediaCacheCoordinatorDeps) {
  const chunkSize = Math.max(1, deps.chunkSize ?? CHECK_LIVE_CHUNK_SIZE)
  const inFlightReconciles = new Map<string, Promise<ReconcileResult>>()

  function resolveSwSender(): SwMessageSender | null {
    if (deps.sendSwMessage !== undefined) return deps.sendSwMessage
    const cs = deps.cacheStorage()
    return cs === defaultCacheStorage() ? sendServiceWorkerMessage : null
  }

  async function invalidatePendingWrites(dbGuid: string): Promise<boolean> {
    const tasks: Promise<boolean>[] = []
    if (deps.isDesktop() && deps.invalidateDesktopWrites) {
      tasks.push(
        deps
          .invalidateDesktopWrites(dbGuid)
          .then(() => true)
          .catch(() => false),
      )
    }
    const swSender = resolveSwSender()
    if (swSender) {
      tasks.push(invalidateBrowserMediaCachePendingWrites(dbGuid, swSender))
    }
    if (tasks.length === 0) return true
    const results = await Promise.all(tasks)
    return results.every(Boolean)
  }

  async function listAllCachedHashes(dbGuid: string): Promise<string[]> {
    const hashes = new Set<string>()
    if (deps.isDesktop()) {
      try {
        for (const h of await deps.listDesktopHashes(dbGuid)) {
          if (typeof h === 'string' && h.length > 0) hashes.add(h)
        }
      } catch {
        // Ignore IPC errors when bridge is unavailable.
      }
    }
    for (const h of await listBrowserCachedHashes(dbGuid, deps.cacheStorage())) {
      hashes.add(h)
    }
    return [...hashes]
  }

  async function evictAllCaches(dbGuid: string, hashes: string[]): Promise<void> {
    if (hashes.length === 0) return
    deps.evictMemoryHashes?.(hashes)
    const tasks: Promise<unknown>[] = [
      evictBrowserCacheHashes(dbGuid, hashes, deps.cacheStorage(), resolveSwSender()),
    ]
    if (deps.isDesktop()) {
      tasks.push(deps.evictDesktopHashes(dbGuid, hashes).catch(() => 0))
    }
    await Promise.all(tasks)
  }

  async function clearAllCaches(dbGuid?: string): Promise<void> {
    deps.clearMemoryCache?.()
    const tasks: Promise<unknown>[] = [
      clearBrowserMediaCache(dbGuid, deps.cacheStorage(), resolveSwSender()),
    ]
    if (deps.isDesktop() && deps.clearDesktopCache) {
      tasks.push(deps.clearDesktopCache(dbGuid).catch(() => {}))
    }
    await Promise.all(tasks)
  }

  async function syncProfileStates(
    profiles: ReadonlyArray<{ db_guid?: unknown; dbGuid?: unknown; has_pin?: unknown; hasPin?: unknown }>,
  ): Promise<void> {
    const states: ProfilePinState[] = []
    for (const p of profiles || []) {
      if (!p || typeof p !== 'object') continue
      const dbGuid = typeof p.dbGuid === 'string' ? p.dbGuid : typeof p.db_guid === 'string' ? p.db_guid : ''
      const hasPin = typeof p.hasPin === 'boolean' ? p.hasPin : typeof p.has_pin === 'boolean' ? p.has_pin : null
      if (dbGuid && hasPin !== null) {
        states.push({ dbGuid, hasPin })
      }
    }
    if (states.length === 0) return
    const tasks: Promise<unknown>[] = [
      syncBrowserMediaCacheProfileStates(states, deps.cacheStorage(), resolveSwSender()),
    ]
    if (deps.isDesktop() && deps.syncDesktopProfileStates) {
      tasks.push(deps.syncDesktopProfileStates(states).catch(() => {}))
    }
    await Promise.all(tasks)
  }

  async function handleProfileUpdatedEvent(
    payload: { db_guid?: unknown; has_pin?: unknown } | null | undefined,
  ): Promise<void> {
    if (!payload || typeof payload !== 'object') return
    if (typeof payload.db_guid !== 'string' || !payload.db_guid || typeof payload.has_pin !== 'boolean') {
      return
    }
    await syncProfileStates([payload])
    if (payload.has_pin && deps.isDesktop()) {
      await deps.clearDesktopDragCache().catch(() => {})
    }
  }

  /**
   * Handle an online permanent-deletion WebSocket event.
   * Immediately evicts deleted hashes and clears remote dragCache.
   */
  async function handlePermanentDeletionEvent(
    payload: PermanentDeletionEventPayload | null | undefined,
  ): Promise<void> {
    if (!payload || typeof payload !== 'object') return

    const dbGuid =
      typeof payload.db_guid === 'string' && payload.db_guid
        ? payload.db_guid
        : deps.getCurrentDbGuid()

    const hashes = new Set<string>()
    if (Array.isArray(payload.file_hashes)) {
      for (const h of payload.file_hashes) {
        if (typeof h === 'string' && h.length > 0) hashes.add(h)
      }
    }
    if (typeof payload.file_hash === 'string' && payload.file_hash.length > 0) {
      hashes.add(payload.file_hash)
    }

    const mediaIds: number[] = []
    if (typeof payload.media_id === 'number' && Number.isFinite(payload.media_id)) {
      mediaIds.push(payload.media_id)
    }
    if (Array.isArray(payload.media_ids)) {
      for (const id of payload.media_ids) {
        if (typeof id === 'number' && Number.isFinite(id)) mediaIds.push(id)
      }
    }

    if (dbGuid && hashes.size > 0) {
      await evictAllCaches(dbGuid, [...hashes])
    }

    if (deps.isDesktop()) {
      await deps.clearDesktopDragCache(mediaIds.length > 0 ? mediaIds : undefined).catch(() => {})
    }

    const serverEpoch = payload.deletion_epoch
    if (dbGuid && typeof serverEpoch === 'number' && Number.isInteger(serverEpoch) && serverEpoch >= 0) {
      const storage = deps.storage()
      const lastSeen = getLastSeenDeletionEpoch(dbGuid, storage)
      if (lastSeen === null) {
        // First time observing an epoch for this profile: reconcile any pre-existing
        // cached hashes instead of blindly advancing.
        await reconcileDeletionEpoch(dbGuid, serverEpoch)
      } else if (serverEpoch === lastSeen + 1) {
        setLastSeenDeletionEpoch(dbGuid, serverEpoch, storage)
      } else if (serverEpoch > lastSeen + 1) {
        // We missed at least one intermediate deletion while connected/reconnecting.
        await reconcileDeletionEpoch(dbGuid, serverEpoch)
      }
    }
  }

  /**
   * Reconcile local caches against `serverEpoch` on connect/reconnect/bootstrap.
   * Sends zero HTTP requests when epochs match or when no hashes are cached.
   *
   * - Always clears desktop `dragCache` whenever `serverEpoch > 0` and the epoch
   *   changed (remote drag copies use ID-based URLs absent from surgical hash caches).
   * - Advances `last_seen_deletion_epoch` ONLY when every chunk in a reconciliation
   *   pass reported the exact same `deletion_epoch >= serverEpoch`.
   */
  async function reconcileDeletionEpoch(
    dbGuid: string | null | undefined,
    serverEpoch: number | null | undefined,
  ): Promise<ReconcileResult> {
    if (
      typeof dbGuid !== 'string' ||
      !dbGuid ||
      typeof serverEpoch !== 'number' ||
      !Number.isInteger(serverEpoch) ||
      serverEpoch < 0
    ) {
      return { checked: 0, evicted: 0, requests: 0 }
    }

    const storage = deps.storage()
    const lastSeen = getLastSeenDeletionEpoch(dbGuid, storage)
    if (lastSeen !== null && lastSeen === serverEpoch) {
      return { checked: 0, evicted: 0, requests: 0 }
    }

    const inflightKey = `${dbGuid}:${serverEpoch}`
    const existing = inFlightReconciles.get(inflightKey)
    if (existing) return existing

    const run = (async (): Promise<ReconcileResult> => {
      // Decoded images in memory are not listed with the persistent caches;
      // a missed deletion drops them all (a handful, cheap to warm again).
      deps.clearMemoryCache?.()
      // Clear desktop dragCache whenever reconnect observes a changed non-zero
      // epoch — even if the surgical hash cache has zero cached or dead hashes.
      let dragCacheCleared = false
      if (deps.isDesktop() && serverEpoch > 0) {
        await deps.clearDesktopDragCache().catch(() => {})
        dragCacheCleared = true
      }

      const apiBase = deps.getApiBase()
      const profileId = deps.getCurrentProfileId()
      const pin = deps.getCachedPin(profileId)
      const headers: Record<string, string> = { 'Content-Type': 'application/json' }
      if (profileId) headers['X-Profile-ID'] = profileId
      if (pin) headers['X-Profile-PIN'] = pin

      let targetEpoch = serverEpoch
      let totalRequests = 0
      let totalEvicted = 0
      let lastChecked = 0

      for (let attempt = 0; attempt < MAX_RECONCILE_ATTEMPTS; attempt += 1) {
        const barrierOk = await invalidatePendingWrites(dbGuid)
        if (!barrierOk) {
          // A service worker or desktop barrier timed out / failed while writes may
          // still be streaming; keep lastSeen unchanged so next reconnect retries.
          return { checked: lastChecked, evicted: totalEvicted, requests: totalRequests }
        }
        const cachedHashes = await listAllCachedHashes(dbGuid)
        lastChecked = cachedHashes.length
        if (cachedHashes.length === 0) {
          setLastSeenDeletionEpoch(dbGuid, targetEpoch, storage)
          return { checked: 0, evicted: totalEvicted, requests: totalRequests }
        }

        const liveSet = new Set<string>()
        let passEpoch: number | null = null
        let maxSeenEpoch = targetEpoch
        let epochShiftedMidPass = false

        for (let i = 0; i < cachedHashes.length; i += chunkSize) {
          const chunk = cachedHashes.slice(i, i + chunkSize)
          totalRequests += 1
          let response: Response
          try {
            response = await deps.fetchImpl(
              `${apiBase}/db/${encodeURIComponent(dbGuid)}/cache/check-live`,
              {
                method: 'POST',
                headers,
                body: JSON.stringify({ hashes: chunk }),
                cache: 'no-store',
              },
            )
          } catch {
            // Offline or aborted: keep lastSeen unchanged so next reconnect retries.
            return { checked: lastChecked, evicted: totalEvicted, requests: totalRequests }
          }
          if (!response.ok) {
            // E.g. 403 while PIN-locked: keep lastSeen unchanged and retry after unlock.
            return { checked: lastChecked, evicted: totalEvicted, requests: totalRequests }
          }
          const data = (await response.json()) as { live?: unknown; deletion_epoch?: unknown }
          if (Array.isArray(data?.live)) {
            for (const h of data.live) {
              if (typeof h === 'string') liveSet.add(h)
            }
          }
          const chunkEpoch =
            typeof data?.deletion_epoch === 'number' &&
            Number.isInteger(data.deletion_epoch) &&
            data.deletion_epoch >= 0
              ? data.deletion_epoch
              : null
          if (chunkEpoch === null) {
            epochShiftedMidPass = true
          } else {
            if (chunkEpoch > maxSeenEpoch) maxSeenEpoch = chunkEpoch
            if (passEpoch === null) {
              passEpoch = chunkEpoch
            } else if (chunkEpoch !== passEpoch) {
              epochShiftedMidPass = true
            }
          }
        }

        const deadHashes = cachedHashes.filter((h) => !liveSet.has(h))
        if (deadHashes.length > 0) {
          await evictAllCaches(dbGuid, deadHashes)
          totalEvicted += deadHashes.length
        }
        if (deps.isDesktop() && !dragCacheCleared && (deadHashes.length > 0 || maxSeenEpoch > 0)) {
          await deps.clearDesktopDragCache().catch(() => {})
          dragCacheCleared = true
        }

        if (!epochShiftedMidPass && passEpoch !== null && passEpoch >= targetEpoch) {
          setLastSeenDeletionEpoch(dbGuid, passEpoch, storage)
          return { checked: lastChecked, evicted: totalEvicted, requests: totalRequests }
        }

        // Another deletion occurred between chunks; retry with the newer target
        // epoch so earlier chunks are re-checked before persisting any epoch.
        targetEpoch = Math.max(targetEpoch, maxSeenEpoch)
        if (deps.isDesktop() && targetEpoch > 0) {
          await deps.clearDesktopDragCache().catch(() => {})
          dragCacheCleared = true
        }
      }

      // Retries exhausted while deletions were continuously occurring: leave
      // last_seen_deletion_epoch unchanged so the next reconnect reconciles again.
      return { checked: lastChecked, evicted: totalEvicted, requests: totalRequests }
    })()

    inFlightReconciles.set(inflightKey, run)
    try {
      return await run
    } finally {
      inFlightReconciles.delete(inflightKey)
    }
  }

  return {
    handlePermanentDeletionEvent,
    handleProfileUpdatedEvent,
    reconcileDeletionEpoch,
    listAllCachedHashes,
    evictAllCaches,
    clearAllCaches,
    syncProfileStates,
  }
}
