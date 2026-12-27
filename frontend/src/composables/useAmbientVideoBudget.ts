/**
 * App-wide concurrency budget for ambient looping <video> elements (e.g. chat
 * messages and inline media collections).
 *
 * Without a cap, a long chat with dozens of video messages or a multi-video
 * collection grid mounts and decodes every visible (and offscreen) video at
 * once, pegging renderer/GPU CPU and saturating Chromium's 6-connection
 * HTTP/1.1 pool. Because Electron windows disable backgroundThrottling for
 * privacy-cover responsiveness, hidden/occluded windows and chat views behind
 * an open slideshow would otherwise keep decoding indefinitely.
 *
 * Rules:
 * - At most MAX_AMBIENT_VIDEOS ambient videos may decode simultaneously.
 * - While any slideshow is open or the document is hidden, ambient slots drop
 *   to 0 so the slideshow owns the decoders and connection pool.
 * - Priority candidates (e.g. an audible audition or hovered tile) claim slots
 *   ahead of passive ambient tiles; ties break by proximity to viewport center.
 */
import { onBeforeUnmount, ref, watch, type ComputedRef, type Ref } from 'vue'
import { useTabNavigation } from './useTabNavigation'

export const MAX_AMBIENT_VIDEOS = 2

export interface AmbientVideoCandidate {
  getEl: () => HTMLElement | null | undefined
  priority?: () => 'high' | 'normal'
}

interface Entry {
  granted: Ref<boolean>
  candidate: AmbientVideoCandidate
  order: number
}

const candidates = new Set<Entry>()
let nextOrder = 1
let listenersInstalled = false
let scheduled = false
let stopSlideshowWatch: (() => void) | null = null

function isSuspended(): boolean {
  if (typeof document !== 'undefined' && document.hidden) return true
  const { slideshowActive } = useTabNavigation()
  return Boolean(slideshowActive.value)
}

function viewportScore(el: HTMLElement | null | undefined): number {
  if (!el || !el.isConnected) return Number.POSITIVE_INFINITY
  if (typeof window === 'undefined') return 0
  const rect = el.getBoundingClientRect()
  if (rect.width <= 0 || rect.height <= 0) return Number.POSITIVE_INFINITY
  // Must actually overlap the viewport (small margin allowed for edge tiles).
  const margin = 60
  if (
    rect.bottom < -margin ||
    rect.top > window.innerHeight + margin ||
    rect.right < -margin ||
    rect.left > window.innerWidth + margin
  ) {
    return Number.POSITIVE_INFINITY
  }
  const dx = rect.left + rect.width / 2 - window.innerWidth / 2
  const dy = rect.top + rect.height / 2 - window.innerHeight / 2
  return dx * dx + dy * dy
}

export function recomputeAmbientVideoSlots(): void {
  scheduled = false
  if (candidates.size === 0) return

  if (isSuspended()) {
    for (const entry of candidates) {
      if (entry.granted.value) entry.granted.value = false
    }
    return
  }

  const ranked: Array<{ entry: Entry; high: boolean; score: number }> = []
  for (const entry of candidates) {
    const score = viewportScore(entry.candidate.getEl())
    if (!Number.isFinite(score)) {
      if (entry.granted.value) entry.granted.value = false
      continue
    }
    const high = entry.candidate.priority?.() === 'high'
    ranked.push({ entry, high, score })
  }

  ranked.sort((a, b) => {
    if (a.high !== b.high) return a.high ? -1 : 1
    if (a.score !== b.score) return a.score - b.score
    return a.entry.order - b.entry.order
  })

  const winners = new Set<Entry>()
  for (let i = 0; i < Math.min(MAX_AMBIENT_VIDEOS, ranked.length); i++) {
    winners.add(ranked[i].entry)
  }

  // Release losers before admitting winners so torn-down decoders free up
  // their pipeline and HTTP connection before new <video> elements mount.
  for (const entry of candidates) {
    if (!winners.has(entry) && entry.granted.value) entry.granted.value = false
  }
  for (const entry of winners) {
    if (!entry.granted.value) entry.granted.value = true
  }
}

function scheduleRecompute(): void {
  if (scheduled || candidates.size === 0) return
  scheduled = true
  if (typeof requestAnimationFrame === 'function') {
    requestAnimationFrame(recomputeAmbientVideoSlots)
  } else {
    setTimeout(recomputeAmbientVideoSlots, 0)
  }
}

function onVisibilityChange(): void {
  recomputeAmbientVideoSlots()
}

function installGlobalListeners(): void {
  if (listenersInstalled) return
  listenersInstalled = true
  if (typeof window !== 'undefined') {
    window.addEventListener('scroll', scheduleRecompute, { capture: true, passive: true })
    window.addEventListener('resize', scheduleRecompute, { passive: true })
  }
  if (typeof document !== 'undefined') {
    document.addEventListener('visibilitychange', onVisibilityChange)
  }
  const { slideshowActive } = useTabNavigation()
  stopSlideshowWatch = watch(slideshowActive, () => recomputeAmbientVideoSlots())
}

function uninstallGlobalListeners(): void {
  if (!listenersInstalled) return
  listenersInstalled = false
  if (typeof window !== 'undefined') {
    window.removeEventListener('scroll', scheduleRecompute, { capture: true })
    window.removeEventListener('resize', scheduleRecompute)
  }
  if (typeof document !== 'undefined') {
    document.removeEventListener('visibilitychange', onVisibilityChange)
  }
  stopSlideshowWatch?.()
  stopSlideshowWatch = null
}

/**
 * Request an ambient playback slot while `wanted` is true.
 * Returns a reactive boolean that flips true only while this tile holds one of
 * the app-wide ambient video decoder slots.
 */
export function useAmbientVideoSlot(
  wanted: Ref<boolean> | ComputedRef<boolean>,
  candidate: AmbientVideoCandidate,
): Ref<boolean> {
  const granted = ref(false)
  const entry: Entry = { granted, candidate, order: nextOrder++ }

  function attach() {
    if (candidates.has(entry)) return
    candidates.add(entry)
    installGlobalListeners()
    recomputeAmbientVideoSlots()
  }

  function detach() {
    if (!candidates.delete(entry)) return
    granted.value = false
    if (candidates.size === 0) {
      uninstallGlobalListeners()
    } else {
      recomputeAmbientVideoSlots()
    }
  }

  watch(wanted, (isWanted) => {
    if (isWanted) attach()
    else detach()
  }, { immediate: true })

  onBeforeUnmount(detach)

  return granted
}
