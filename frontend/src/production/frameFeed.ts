// Keeps the player's drawn frames coming. The server draws the frames of
// words and graphics in the background; this asks how far along they are,
// tells it where the playhead is (a scrub's frame goes first), and loads each
// finished frame into an image that is decoded before the player shows it, so
// swapping frames never flashes. Playback never waits for any of it: the
// player shows the nearest frame that is ready.
import { reactive } from 'vue'
import { fetchFramesStatus, frameUrl } from './api'
import type { DrawnFrames, Timeline, TimelineItem } from './types'

const POLL_MS = 150
const IDLE_MS = 1500
const MAX_IMAGES = 900

export class FrameFeed {
  /** Frames decoded and ready to show, by key. */
  private images = new Map<string, HTMLImageElement>()
  private drawn = new Set<string>()
  private token: string | null = null
  private since = 0
  private timer: ReturnType<typeof setTimeout> | null = null
  private busy = false
  private exactAt: number | null = null
  private items: Array<{ id: string; frames: DrawnFrames }> = []
  private disposed = false
  /** How much of each element is drawn at full size, 0..1, for elements not done yet. */
  progress = reactive<Record<string, number>>({})

  constructor(private playhead: () => number, private onUnknown: () => void) {}

  setTimeline(doc: Timeline | null) {
    this.items = []
    for (const t of doc?.tracks || []) {
      for (const it of t.items as TimelineItem[]) {
        const fr = (it as any).frames as DrawnFrames | undefined
        if (fr) this.items.push({ id: it.id, frames: fr })
      }
    }
    const token = doc?.frames_token || null
    if (token !== this.token) {
      this.token = token
      this.since = 0
    }
    this.updateProgress()
    this.kick(0)
  }

  /** The playhead was put somewhere by hand: draw what is there first. */
  focus(t: number) {
    this.exactAt = t
    this.kick(0)
  }

  /** A decoded image of the frame, or null while it is not ready. */
  image(key: string): HTMLImageElement | null {
    const img = this.images.get(key)
    if (img) {
      // Most recently used last, so the oldest go first.
      this.images.delete(key)
      this.images.set(key, img)
    }
    return img || null
  }

  isDrawn(key: string) { return this.drawn.has(key) }

  dispose() {
    this.disposed = true
    if (this.timer) clearTimeout(this.timer)
    this.timer = null
    this.images.clear()
  }

  private kick(ms: number) {
    if (this.disposed) return
    if (this.timer) clearTimeout(this.timer)
    this.timer = setTimeout(() => { void this.poll() }, ms)
  }

  private async poll() {
    this.timer = null
    if (this.disposed || !this.token || this.busy) return
    this.busy = true
    const token = this.token
    const exact = this.exactAt
    this.exactAt = null
    try {
      const res = await fetchFramesStatus(token, exact ?? this.playhead(), this.since, exact != null)
      if (this.disposed || token !== this.token) return
      if (!res.known) {
        // The server forgot these frames (it restarted): the timeline names them again.
        this.onUnknown()
        return
      }
      this.since = res.next ?? this.since
      for (const key of res.ready || []) {
        this.drawn.add(key)
        void this.load(key)
      }
    } catch {
      // Not reachable for a moment: try again a little later.
    } finally {
      this.busy = false
    }
    if (this.disposed) return
    const pending = this.items.some(({ frames }) => frames.full.some(k => !this.drawn.has(k)))
    this.kick(pending ? POLL_MS : IDLE_MS)
  }

  private async load(key: string) {
    if (this.images.has(key)) return
    const img = new Image()
    img.decoding = 'async'
    img.src = frameUrl(key)
    try {
      await img.decode()
    } catch {
      return
    }
    if (this.disposed) return
    this.images.set(key, img)
    while (this.images.size > MAX_IMAGES) {
      const oldest = this.images.keys().next().value as string
      this.images.delete(oldest)
    }
    this.updateProgress()
  }

  private updateProgress() {
    const seen = new Set<string>()
    for (const { id, frames } of this.items) {
      seen.add(id)
      const done = frames.full.filter(k => this.images.has(k)).length / Math.max(1, frames.full.length)
      if (done >= 1) delete this.progress[id]
      else this.progress[id] = done
    }
    for (const id of Object.keys(this.progress)) if (!seen.has(id)) delete this.progress[id]
  }
}

/** Which frame of an element is on screen `dt` seconds into it. */
export function frameIndex(frames: DrawnFrames, dt: number): number {
  const at = frames.at
  let lo = 0
  let hi = at.length - 1
  while (lo < hi) {
    const mid = (lo + hi + 1) >> 1
    if (at[mid] <= dt + 1e-6) lo = mid
    else hi = mid - 1
  }
  return lo
}

/**
 * The image to show for frame `i`: the full one, else the small one, else the
 * nearest frame (either size) that is ready; null when nothing is.
 */
export function pickFrame(feed: { image(key: string): HTMLImageElement | null }, frames: DrawnFrames, i: number): { img: HTMLImageElement; key: string; exact: boolean } | null {
  const at = (j: number) => {
    const full = frames.full[j]
    const img = full ? feed.image(full) : null
    if (img) return { img, key: full, exact: j === i }
    const low = frames.low?.[j]
    const small = low ? feed.image(low) : null
    return small ? { img: small, key: low!, exact: false } : null
  }
  const here = at(i)
  if (here) return here
  for (let d = 1; d < frames.full.length; d++) {
    const before = i - d >= 0 ? at(i - d) : null
    if (before) return { ...before, exact: false }
    const after = i + d < frames.full.length ? at(i + d) : null
    if (after) return { ...after, exact: false }
  }
  return null
}
