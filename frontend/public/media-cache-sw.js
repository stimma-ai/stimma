/**
 * Surgical, file_hash-keyed Cache Storage Service Worker for web/mobile clients.
 *
 * The backend serves media and thumbnails with `Cache-Control: no-store` so
 * Chromium/WebKit's opaque HTTP disk cache never retains deleted media bytes.
 * For non-Electron browser clients (LAN/WAN/cellular), this Service Worker
 * caches eligible hash-keyed media GET responses in Cache Storage
 * (`stimma-media-cache-v1`), where the page can list cached `file_hash`es and
 * surgically delete individual entries on permanent deletion or reconnect.
 *
 * Security & consistency invariants:
 * 1. Requests carrying profile PIN credentials or Range headers bypass this cache.
 * 2. Cache hits are served ONLY for `dbGuid`s confirmed open (no PIN) in the
 *    current worker session via `X-Stimma-Profile-Open: 1` or profile-state sync.
 *    Enabling a PIN or receiving 401/403 immediately revokes authorization and
 *    evicts that profile's cached bytes.
 * 3. All Cache Storage writes and evictions are serialized through `cacheOpChain`
 *    and guarded by monotonic invalidation tokens so an in-flight fetch started
 *    before a permanent deletion or PIN-lock can never write stale bytes back.
 */

const MEDIA_CACHE_NAME = 'stimma-media-cache-v1'
const MAX_ENTRY_BYTES = 16 * 1024 * 1024 // 16 MiB
const MAX_ENTRIES = 1500

const SAFE_SEGMENT_RE = /^[a-zA-Z0-9_-]{1,128}$/
const THUMB_PATH_RE = /^\/api\/db\/([^/]+)\/thumbnail\/([^/]+)$/
const BY_HASH_PATH_RE =
  /^\/api\/db\/([^/]+)\/media\/by-hash\/([^/]+)\/(?:variant\/[^/]+|file|playback(?:\/.*)?|mse-loop(?:\/.*)?)$/

const authorizedOpenDbGuids = new Set()

let globalGen = 0
const dbGens = new Map()
const hashGens = new Map()
let cacheOpChain = Promise.resolve()

function hashGenKey(dbGuid, fileHash) {
  return `${dbGuid}\0${fileHash}`
}

function beginWrite(dbGuid, fileHash) {
  return {
    dbGuid,
    fileHash,
    globalGen,
    dbGen: dbGens.get(dbGuid) ?? 0,
    hashGen: hashGens.get(hashGenKey(dbGuid, fileHash)) ?? 0,
  }
}

function isTokenCurrent(token) {
  if (!token) return false
  if (token.globalGen !== globalGen) return false
  if (token.dbGen !== (dbGens.get(token.dbGuid) ?? 0)) return false
  if (token.hashGen !== (hashGens.get(hashGenKey(token.dbGuid, token.fileHash)) ?? 0)) {
    return false
  }
  return true
}

function bumpGlobalGen() {
  globalGen += 1
}

function bumpDbGen(dbGuid) {
  dbGens.set(dbGuid, (dbGens.get(dbGuid) ?? 0) + 1)
}

function bumpHashGen(dbGuid, fileHash) {
  const key = hashGenKey(dbGuid, fileHash)
  hashGens.set(key, (hashGens.get(key) ?? 0) + 1)
}

function enqueueCacheOp(task) {
  const next = cacheOpChain.then(task, task)
  cacheOpChain = next.catch(() => {})
  return next
}

function hasPinCredential(request) {
  if (request.headers.has('x-profile-pin')) return true
  if (request.headers.has('authorization')) return true
  return /(?:[?&]pin=|\/pin\/)/i.test(request.url)
}

function parseMediaUrl(rawUrl) {
  let url
  try {
    url = new URL(rawUrl)
  } catch {
    return null
  }
  if (url.origin !== self.location.origin) return null

  const match = THUMB_PATH_RE.exec(url.pathname) || BY_HASH_PATH_RE.exec(url.pathname)
  if (!match) return null

  try {
    const dbGuid = decodeURIComponent(match[1])
    const fileHash = decodeURIComponent(match[2])
    if (!SAFE_SEGMENT_RE.test(dbGuid) || !SAFE_SEGMENT_RE.test(fileHash)) return null
    return { dbGuid, fileHash }
  } catch {
    return null
  }
}

function parseCacheableMediaRequest(request) {
  if (request.method !== 'GET') return null
  if (request.headers.has('range')) return null
  if (hasPinCredential(request)) return null
  return parseMediaUrl(request.url)
}

async function trimCacheIfNeeded(cache) {
  const keys = await cache.keys()
  if (keys.length <= MAX_ENTRIES) return
  const excess = keys.length - MAX_ENTRIES
  for (let i = 0; i < excess; i++) {
    await cache.delete(keys[i])
  }
}

function evictHashesSerialized(dbGuid, hashes) {
  const targets = new Set()
  for (const h of hashes || []) {
    if (typeof h === 'string' && h.length > 0) {
      targets.add(h)
      bumpHashGen(dbGuid, h)
    }
  }
  if (!dbGuid || targets.size === 0) return Promise.resolve(0)

  return enqueueCacheOp(async () => {
    const cache = await caches.open(MEDIA_CACHE_NAME)
    const keys = await cache.keys()
    let deleted = 0
    for (const req of keys) {
      const parsed = parseMediaUrl(req.url)
      if (parsed && parsed.dbGuid === dbGuid && targets.has(parsed.fileHash)) {
        const ok = await cache.delete(req)
        if (ok) deleted += 1
      }
    }
    return deleted
  })
}

function clearDbGuidSerialized(dbGuid) {
  if (!dbGuid) return clearAllSerialized()
  authorizedOpenDbGuids.delete(dbGuid)
  bumpDbGen(dbGuid)
  return enqueueCacheOp(async () => {
    const cache = await caches.open(MEDIA_CACHE_NAME)
    const keys = await cache.keys()
    for (const req of keys) {
      const parsed = parseMediaUrl(req.url)
      if (parsed && parsed.dbGuid === dbGuid) {
        await cache.delete(req)
      }
    }
  })
}

function invalidatePendingWritesSerialized(dbGuid) {
  if (!dbGuid) return Promise.resolve()
  bumpDbGen(dbGuid)
  // Drain any already-queued cache writes before the caller lists cached keys.
  return enqueueCacheOp(async () => {})
}

function clearAllSerialized() {
  authorizedOpenDbGuids.clear()
  bumpGlobalGen()
  return enqueueCacheOp(async () => {
    await caches.delete(MEDIA_CACHE_NAME)
  })
}

function syncProfileStates(states) {
  const tasks = []
  for (const state of states || []) {
    if (!state || typeof state.dbGuid !== 'string' || !state.dbGuid) continue
    if (state.hasPin === true) {
      tasks.push(clearDbGuidSerialized(state.dbGuid))
    } else if (state.hasPin === false) {
      authorizedOpenDbGuids.add(state.dbGuid)
    }
  }
  return Promise.all(tasks)
}

async function handleMediaFetch(request, parsed, waitUntil) {
  if (authorizedOpenDbGuids.has(parsed.dbGuid)) {
    const cache = await caches.open(MEDIA_CACHE_NAME)
    const cached = await cache.match(request)
    if (cached && authorizedOpenDbGuids.has(parsed.dbGuid)) {
      return cached
    }
  }

  const token = beginWrite(parsed.dbGuid, parsed.fileHash)
  const response = await fetch(request, { cache: 'no-store' })

  if (response && (response.status === 401 || response.status === 403)) {
    const wipe = clearDbGuidSerialized(parsed.dbGuid).catch(() => {})
    waitUntil?.(wipe)
    return response
  }

  if (response && response.status === 200) {
    const profileOpen = response.headers.get('x-stimma-profile-open') === '1'
    if (!profileOpen) {
      authorizedOpenDbGuids.delete(parsed.dbGuid)
      return response
    }
    const mediaCacheable = response.headers.get('x-stimma-media-cacheable') === '1'
    if (!mediaCacheable) {
      // Transient fallback (e.g., variant generation error serving original):
      // do not store under this URL so subsequent requests retry generation.
      return response
    }

    const contentLength = Number(response.headers.get('content-length'))
    const canCache = !Number.isFinite(contentLength) || contentLength <= MAX_ENTRY_BYTES
    if (canCache) {
      const clone = response.clone()
      const fill = enqueueCacheOp(async () => {
        if (!isTokenCurrent(token)) return
        const cache = await caches.open(MEDIA_CACHE_NAME)
        if (!isTokenCurrent(token)) return
        await cache.put(request, clone)
        if (isTokenCurrent(token)) {
          authorizedOpenDbGuids.add(parsed.dbGuid)
        }
        await trimCacheIfNeeded(cache)
      }).catch(() => {})
      waitUntil?.(fill)
    } else if (isTokenCurrent(token)) {
      authorizedOpenDbGuids.add(parsed.dbGuid)
    }
  }

  return response
}

self.addEventListener('install', () => {
  self.skipWaiting()
})

self.addEventListener('activate', (event) => {
  event.waitUntil(self.clients.claim())
})

self.addEventListener('message', (event) => {
  const data = event.data
  if (!data || typeof data !== 'object') return
  const replyPort = event.ports && event.ports[0] ? event.ports[0] : null
  const reply = (payload) => {
    try {
      replyPort?.postMessage(payload)
    } catch {
      // Ignore detached reply port.
    }
  }

  let work = null
  if (data.type === 'EVICT_HASHES') {
    work = evictHashesSerialized(data.dbGuid, data.hashes).then((deleted) =>
      reply({ ok: true, deleted }),
    )
  } else if (data.type === 'INVALIDATE_PENDING_WRITES') {
    work = invalidatePendingWritesSerialized(data.dbGuid).then(() => reply({ ok: true }))
  } else if (data.type === 'CLEAR_DB_GUID') {
    work = clearDbGuidSerialized(data.dbGuid).then(() => reply({ ok: true }))
  } else if (data.type === 'CLEAR_ALL') {
    work = clearAllSerialized().then(() => reply({ ok: true }))
  } else if (data.type === 'SYNC_PROFILE_STATES') {
    work = syncProfileStates(data.states).then(() => reply({ ok: true }))
  }

  if (work) {
    event.waitUntil(work.catch(() => reply({ ok: false })))
  }
})

self.addEventListener('fetch', (event) => {
  const parsed = parseCacheableMediaRequest(event.request)
  if (!parsed) return
  event.respondWith(handleMediaFetch(event.request, parsed, (p) => event.waitUntil(p)))
})
