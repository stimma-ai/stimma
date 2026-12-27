/**
 * App-wide cache of fetched and decoded images, keyed by URL.
 *
 * Media is served `no-store` (see backend media_files.py), so the browser's
 * HTTP cache never keeps it; only the hash-keyed media cache (Electron proxy
 * or Service Worker) does. Holding the Image objects here also skips decode
 * time when a viewer swaps to a picture it warmed earlier, so stepping
 * through results paints at once. The slideshow and the chat's image viewers
 * share this one budget, so each warms the other.
 *
 * A screen bitmap (2560 px long side) is about 26 MB against 64 MB for a
 * 16 MP original, so the budget holds ±3 neighbors plus the current picture,
 * and at most three originals (images too small for a `screen` variant).
 */
export const DECODED_IMAGE_CACHE_LIMIT = 8
export const ORIGINAL_DECODED_CACHE_LIMIT = 3

const cache = new Map() // url -> { image, promise, ready, heavy, cancel }
// Told which hashes left (null: everything), so a viewer still showing one
// while it waits for the next picture can drop it too.
const evictionListeners = new Set()

/** Call `listener(hashes | null)` on privacy eviction. Returns unsubscribe. */
export function onDecodedImageEviction(listener) {
  evictionListeners.add(listener)
  return () => evictionListeners.delete(listener)
}
let evictionGeneration = 0
/** Bumps on every privacy eviction: async warmers check it before refilling. */
export function decodedImageEvictionGeneration() {
  return evictionGeneration
}
function notifyEviction(hashes) {
  evictionGeneration += 1
  for (const listener of evictionListeners) listener(hashes)
}

function evict(url) {
  const entry = cache.get(url)
  cache.delete(url)
  // Abort a speculative load still in flight and let the bitmap go.
  entry?.cancel()
}

function retain(url, entry) {
  cache.delete(url)
  cache.set(url, entry)
  while (cache.size > DECODED_IMAGE_CACHE_LIMIT) evict(cache.keys().next().value)
  const heavy = [...cache].filter(([, cached]) => cached.heavy)
  for (let i = 0; i < heavy.length - ORIGINAL_DECODED_CACHE_LIMIT; i++) evict(heavy[i][0])
}

/**
 * Fetch and decode `url`, keeping it warm. Resolves true once it can paint
 * without a blank frame, false on error or cancellation. `heavy`: the URL is
 * an original rather than a `screen` variant or thumbnail. When `signal` is
 * provided, aborting cancels the in-flight load only if no other caller is
 * waiting on the same URL.
 */
export function preloadAndDecodeImage(url, { heavy = false, priority = 'low', signal = null } = {}) {
  if (!url || signal?.aborted) return Promise.resolve(false)
  const attachCaller = (entry) => {
    if (!signal) {
      entry.pinned = true
      return entry.promise
    }
    if (entry.settled) return Promise.resolve(entry.ready)
    return new Promise((resolve) => {
      entry.cancellableWaiters += 1
      let done = false
      const finishCaller = (loaded) => {
        if (done) return
        done = true
        signal.removeEventListener('abort', onAbort)
        entry.waiters.delete(finishCaller)
        entry.cancellableWaiters = Math.max(0, entry.cancellableWaiters - 1)
        resolve(loaded)
      }
      const onAbort = () => {
        finishCaller(false)
        if (!entry.ready && !entry.pinned && entry.cancellableWaiters === 0 && cache.get(url) === entry) {
          evict(url)
        }
      }
      entry.waiters.add(finishCaller)
      signal.addEventListener('abort', onAbort, { once: true })
    })
  }

  const cached = cache.get(url)
  if (cached) {
    retain(url, cached)
    return attachCaller(cached)
  }

  let image = new Image()
  image.fetchPriority = priority
  const entry = {
    image,
    promise: null,
    ready: false,
    settled: false,
    heavy,
    pinned: false,
    cancellableWaiters: 0,
    waiters: new Set(),
    cancel: null,
  }
  entry.promise = new Promise((resolve) => {
    const notifyWaiters = (loaded) => {
      entry.settled = true
      for (const fn of [...entry.waiters]) fn(loaded)
      entry.waiters.clear()
      resolve(loaded)
    }
    const finish = async (loaded) => {
      if (entry.settled) return
      image.onload = null
      image.onerror = null
      if (loaded && typeof image.decode === 'function') {
        try { await image.decode() } catch { /* load succeeded; decode may already be complete */ }
      }
      if (entry.settled) return
      if (!loaded && cache.get(url) === entry) cache.delete(url)
      entry.ready = loaded
      notifyWaiters(loaded)
    }
    entry.cancel = () => {
      image.onload = null
      image.onerror = null
      if (!entry.settled) {
        image.src = ''
        notifyWaiters(false)
      }
      entry.image = null
      image = null
    }
    image.onload = () => void finish(true)
    image.onerror = () => void finish(false)
    image.src = url
  })
  retain(url, entry)
  return attachCaller(entry)
}

/** True when `url` is decoded and ready to paint. */
export function isDecodedImageReady(url) {
  return cache.get(url)?.ready === true
}

/** The cached URLs, oldest first (privacy eviction walks these). */
export function decodedImageUrls() {
  return [...cache.keys()]
}

/** Drop one URL, aborting it if still in flight. */
export function evictDecodedImage(url) {
  evict(url)
}

/**
 * Drop every cached URL that names one of `hashes`: permanently deleted media
 * must not stay paintable from memory.
 */
export function evictDecodedImageHashes(hashes) {
  const targets = [...(hashes || [])].filter(h => typeof h === 'string' && h)
  if (!targets.length) return
  for (const url of [...cache.keys()]) {
    if (targets.some(hash => url.includes(hash))) evict(url)
  }
  notifyEviction(targets)
}

/** Drop everything: a profile locked, the cache was reset, or tests. */
export function clearDecodedImageCache() {
  for (const url of [...cache.keys()]) evict(url)
  notifyEviction(null)
}

// A profile locking (by hand, idle expiry, or a refused PIN) leaves nothing
// of it paintable.
if (typeof window !== 'undefined') {
  window.addEventListener('pin-cleared', () => clearDecodedImageCache())
  window.addEventListener('pin-auto-locked', () => clearDecodedImageCache())
}
