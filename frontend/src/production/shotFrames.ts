// The strips of frames drawn along the shots: which are on their way, here or not to be had.
import { reactive } from 'vue'

export interface Strip {
  state: 'loading' | 'ready' | 'failed'
  /** The person has been looking at the loading strip, so the frames fade in over it; only as they come, not when gone back to later. */
  fade: boolean
}

/** Sooner than this, the loading strip was hardly seen: the browser had the frames already. */
const SEEN_MS = 100
/** By now a fade that began when the frames came is over. */
const FADED_MS = 250
// Strips this page has had, whichever editor asked: the next one shows them from its first moment.
const had = new Set<string>()

export function useShotFrames() {
  const strips = reactive<Record<string, Strip>>({})
  // Held for as long as the editor is open, so what is drawn with them is painted at once.
  const pictures: HTMLImageElement[] = []

  /** Whether a picture could be fetched, once it is ready to be painted. */
  function fetched(url: string): Promise<boolean> {
    const img = new Image()
    img.src = url
    pictures.push(img)
    return img.decode().then(() => true, () => false)
  }

  /** Fetch a strip once; one that could not be made is asked for again by the next editor. */
  async function load(url: string, thumbnail: string) {
    if (strips[url]) return
    if (had.has(url)) { strips[url] = { state: 'ready', fade: false }; return }
    strips[url] = { state: 'loading', fade: false }
    const since = performance.now()
    // The thumbnail stands in for the frames, so it goes first. Clips asked for together have all their
    // thumbnails under way before the first strip, which matters: a few strips take every connection there is.
    await fetched(thumbnail)
    const ok = await fetched(url)
    if (ok) had.add(url)
    strips[url] = { state: ok ? 'ready' : 'failed', fade: performance.now() - since > SEEN_MS }
    setTimeout(() => { strips[url].fade = false }, FADED_MS)
  }
  return { strips, load }
}
