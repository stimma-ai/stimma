/**
 * App-level admission control for thumbnail loads.
 *
 * Without this, a fast scroll (or opening the slideshow over a busy view)
 * fires an unbounded burst of <img> requests. The browser's ~6-connection
 * limit then serializes them in DOM order, cache-miss requests hold
 * connections open for the whole server-side generation, and the request the
 * user actually cares about (the visible tile, the slideshow hero) starves.
 *
 * The queue admits a bounded number of thumbnail loads at a time, always
 * picking the tile closest to the viewport center next, so completion order
 * follows what's on screen rather than DOM order. Tiles that unmount or
 * change source while still queued never issue a request at all, and the
 * backend sheds their generation work when an in-flight request is aborted.
 *
 * Extra rules:
 * - While a hero/full-res load is in flight (slideshow), thumbnail admissions
 *   drop to a trickle so the hero owns the connection pool.
 * - A lazy load only holds or competes for a slot while its tile is near the
 *   viewport, so a page with hundreds of tiles never loads the ones nobody
 *   scrolls to, and slow ones scrolled past don't block what is on screen.
 * - The slideshow covers everything else, so its thumbnails go first.
 * - During a fast scroll fling, admissions pause entirely until the scroll
 *   settles — tiles that merely transit the viewport never load.
 */

export interface ThumbnailQueueHandle {
  /** Resolves when this load may set its <img> src. */
  admitted: Promise<void>
  /** Call when the load finished (load or error) to free the slot. */
  done(): void
  /** Call when the tile unmounts or its source changes. */
  cancel(): void
}

interface Entry {
  getEl: () => HTMLElement | null | undefined
  resolve: () => void
  state: 'pending' | 'inflight' | 'settled'
  safetyTimer: ReturnType<typeof setTimeout> | null
  /** Lazy entries wait until their tile is near the viewport. */
  near: boolean
  onLeave?: () => void
  observed: HTMLElement | null
}

// Keep thumbnail concurrency strictly below Chromium's 6-connection HTTP/1.1
// limit so hero images, video playback, and API calls always have headroom.
// While a hero is actively loading, let only a trickle through: none at all
// would leave the filmstrip blank for as long as someone keeps stepping.
const MAX_INFLIGHT = 4
const HERO_INFLIGHT = 2
const FAST_SCROLL_SETTLE_MS = 150
// A slot held longer than this is assumed wedged (lost load event) and freed.
const SLOT_SAFETY_MS = 30000
// How far outside the viewport (or its scroll container) a lazy tile may load.
const LAZY_MARGIN = '1000px'
// Ranks any tile after every slideshow tile; below the score of hidden ones.
const BEHIND_SLIDESHOW = 1e12

const pending = new Set<Entry>()
let inflight = 0
let heroCount = 0
let fastScrollUntil = 0
let pumpScheduled = false
let gateTimer: ReturnType<typeof setTimeout> | null = null

const observedEntries = new WeakMap<Element, Entry>()
let observer: IntersectionObserver | null = null

/** Start watching a lazy entry's tile; its element exists only after mount. */
function observe(entry: Entry) {
  const el = entry.getEl()
  if (!el || typeof IntersectionObserver === 'undefined') {
    entry.near = true
    return
  }
  // scrollMargin is what reaches past the edge of a nested scroll container.
  observer ??= new IntersectionObserver(records => {
    for (const record of records) {
      const watched = observedEntries.get(record.target)
      if (!watched) continue
      watched.near = record.isIntersecting
      if (!watched.near && watched.state === 'inflight') {
        settleEntry(watched)
        watched.onLeave?.()
      }
    }
    schedulePump()
  }, { rootMargin: LAZY_MARGIN, scrollMargin: LAZY_MARGIN } as IntersectionObserverInit)
  entry.observed = el
  observedEntries.set(el, entry)
  observer.observe(el)
}

function unobserve(entry: Entry) {
  if (!entry.observed) return
  // The same tile may already be waiting on its next source.
  if (observedEntries.get(entry.observed) === entry) {
    observedEntries.delete(entry.observed)
    observer?.unobserve(entry.observed)
  }
  entry.observed = null
}

function distanceScore(entry: Entry): number {
  const el = entry.getEl()
  if (!el || !el.isConnected) return Number.POSITIVE_INFINITY
  const rect = el.getBoundingClientRect()
  // Hidden elements measure 0x0 at the origin — load them last, but load them.
  if (rect.width === 0 && rect.height === 0) return Number.MAX_SAFE_INTEGER
  const dx = rect.left + rect.width / 2 - window.innerWidth / 2
  const dy = rect.top + rect.height / 2 - window.innerHeight / 2
  const covered = el.closest('[data-slideshow]') ? 0 : BEHIND_SLIDESHOW
  return covered + dx * dx + dy * dy
}

function settleEntry(entry: Entry) {
  unobserve(entry)
  if (entry.safetyTimer !== null) {
    clearTimeout(entry.safetyTimer)
    entry.safetyTimer = null
  }
  if (entry.state === 'inflight') inflight = Math.max(0, inflight - 1)
  if (entry.state === 'pending') pending.delete(entry)
  entry.state = 'settled'
}

function pump() {
  pumpScheduled = false
  for (const entry of pending) {
    if (!entry.near && !entry.observed) observe(entry)
  }
  const now = performance.now()
  if (now < fastScrollUntil) {
    if (gateTimer === null) {
      gateTimer = setTimeout(() => {
        gateTimer = null
        schedulePump()
      }, fastScrollUntil - now + 10)
    }
    return
  }
  const cap = heroCount > 0 ? HERO_INFLIGHT : MAX_INFLIGHT
  while (inflight < cap && pending.size > 0) {
    let best: Entry | null = null
    let bestScore = Number.POSITIVE_INFINITY
    for (const entry of pending) {
      if (!entry.near) continue
      const score = distanceScore(entry)
      if (best === null || score < bestScore) {
        best = entry
        bestScore = score
      }
    }
    if (!best) return
    pending.delete(best)
    best.state = 'inflight'
    inflight++
    const admitted = best
    admitted.safetyTimer = setTimeout(() => {
      admitted.safetyTimer = null
      if (admitted.state === 'inflight') {
        settleEntry(admitted)
        schedulePump()
      }
    }, SLOT_SAFETY_MS)
    best.resolve()
  }
}

function schedulePump() {
  if (pumpScheduled) return
  pumpScheduled = true
  requestAnimationFrame(pump)
}

/** Register a thumbnail load; resolves when it may start. */
export function enqueueThumbnail(
  getEl: () => HTMLElement | null | undefined,
  /** `onLeave`: a lazy load lost its slot because its tile left the viewport. */
  { lazy = false, onLeave }: { lazy?: boolean; onLeave?: () => void } = {},
): ThumbnailQueueHandle {
  let resolveAdmitted!: () => void
  const admitted = new Promise<void>((resolve) => {
    resolveAdmitted = resolve
  })
  const entry: Entry = { getEl, resolve: resolveAdmitted, state: 'pending', safetyTimer: null, near: !lazy, observed: null, onLeave }
  pending.add(entry)
  schedulePump()
  return {
    admitted,
    done() {
      if (entry.state === 'settled') return
      settleEntry(entry)
      schedulePump()
    },
    cancel() {
      if (entry.state === 'settled') return
      settleEntry(entry)
      schedulePump()
    },
  }
}

/**
 * Mark a full-res hero load as in flight (e.g. the slideshow's main image).
 * While any hero is pending, thumbnail admissions drop to a trickle.
 * Returns a release function; safe to call more than once.
 */
export function beginHeroLoad(): () => void {
  heroCount++
  let released = false
  // Heroes free themselves if the caller loses track (missed load event).
  const safety = setTimeout(release, SLOT_SAFETY_MS)
  function release() {
    if (released) return
    released = true
    clearTimeout(safety)
    heroCount = Math.max(0, heroCount - 1)
    schedulePump()
  }
  return release
}

/**
 * Report a fast scroll fling. Pauses thumbnail admissions until scrolling has
 * settled for a beat, so tiles that merely transit the viewport never load.
 */
export function noteFastScroll() {
  fastScrollUntil = performance.now() + FAST_SCROLL_SETTLE_MS
}
