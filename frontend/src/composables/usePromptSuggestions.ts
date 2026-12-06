/**
 * Suggest, the prompt editor's recommendations in Fluent.
 *
 * It asks, for the prompt as it stands, which written phrases are worth changing (`phrases`:
 * Add Detail or Add Variety, with their kind and label) and which slots it could add (`adds`: a face, the camera,
 * the light, the setting, the time of day; at most three).
 * It runs a moment after typing stops and when the box loses focus, remembers each answer by
 * the exact prompt text, and drops answers that come back for text that has since changed.
 * The answer's shapes and checks are in utils/promptSuggestions.ts. A failure changes nothing.
 */
import { ref, watch, onUnmounted, type Ref } from 'vue'
import axios from 'axios'
import { getApiBase } from '../apiConfig'
import { getCurrentProfileId, useProfile } from './useProfile'
import { cleanSuggestions, type Suggestions } from '../utils/promptSuggestions'

export type { PhraseWay, SuggestedAdd, SuggestedPhrase, Suggestions } from '../utils/promptSuggestions'
export { carryAdds, insertAdd, WAY_NAMES, NO_SUGGESTIONS } from '../utils/promptSuggestions'

/** How long after the last keystroke Suggest runs. */
const SUGGEST_DELAY_MS = 900

export interface PromptSuggestionsOptions {
  /** The prompt as typed. */
  prompt: Ref<string> | (() => string)
  /** Whether Suggest runs at all (Fluent, not Direct, Raw, or suspended during session teardown). */
  active: Ref<boolean> | (() => boolean)
  /** Monotonic session key: changing it drops cached suggestions/kinds and in-flight answers. */
  session?: Ref<number | string> | (() => number | string)
  /** Extra request fields: `project_id`, whose chat model answers. */
  context?: () => Record<string, unknown> | undefined
  /** What is showing now: Suggest keeps those that still fit, so chips stay put. */
  previous?: () => Suggestions
  /** Owning profile ID for this tab so a profile switch before unmount never leaks prompts. */
  profileId?: () => string | null | undefined
}

const read = <T>(v: Ref<T> | (() => T)) => (typeof v === 'function' ? (v as () => T)() : v.value)

export function usePromptSuggestions(o: PromptSuggestionsOptions) {
  const { currentProfileId } = useProfile()
  const initialProfileId = getCurrentProfileId() ?? null
  const ownerProfileId = () => (o.profileId !== undefined ? (o.profileId() ?? null) : initialProfileId)
  const isActive = () => read(o.active) && (currentProfileId.value ?? null) === ownerProfileId()

  /** The latest answer, and the exact text it is for. */
  const answer = ref<{ text: string; suggestions: Suggestions } | null>(null)
  /** The text an answer is on its way for (waiting out the pause, or asked): chips show a
      placeholder meanwhile. */
  const pending = ref<string | null>(null)

  const cache = new Map<string, Suggestions>()
  const inFlight = new Map<string, Promise<Suggestions | null>>()
  const kinds = new Map<string, Promise<string | null>>()
  let timer: ReturnType<typeof setTimeout> | null = null
  let epoch = 0

  const body = (extra: Record<string, unknown>) => ({ ...(o.context?.() || {}), ...extra })
  const requestConfig = () => ({ profileId: ownerProfileId() ?? '' } as any)

  function resetCaches() {
    epoch++
    if (timer) { clearTimeout(timer); timer = null }
    cache.clear()
    inFlight.clear()
    kinds.clear()
    answer.value = null
    pending.value = null
  }

  function fetchFor(text: string): Promise<Suggestions | null> {
    if (!isActive()) return Promise.resolve(null)
    const known = cache.get(text)
    if (known) return Promise.resolve(known)
    let p = inFlight.get(text)
    if (!p) {
      const myEpoch = epoch
      const prev = o.previous?.()
      const previous = prev ? { phrases: prev.phrases.map(p => ({ text: p.text, way: p.way, kind: p.kind, mode: p.mode, label: p.label })), adds: prev.adds.map(a => a.key) } : undefined
      p = axios.post(`${getApiBase()}/prompt-programs/suggest`, body({ prompt: text, previous }), requestConfig())
        .then(({ data }) => {
          if (myEpoch !== epoch || !isActive()) return null
          const s = cleanSuggestions(data)
          cache.set(text, s)
          return s
        })
        .catch(() => null)
        .finally(() => { if (inFlight.get(text) === p) inFlight.delete(text) })
      inFlight.set(text, p)
    }
    return p
  }

  /** Ask now for the prompt as it stands. */
  async function suggestNow() {
    if (timer) { clearTimeout(timer); timer = null }
    const text = read(o.prompt)
    if (!isActive() || !text.trim()) { pending.value = null; return }
    const myEpoch = epoch
    pending.value = text
    const s = await fetchFor(text)
    if (myEpoch !== epoch) return
    if (pending.value === text) pending.value = null
    // A late answer for text that has changed since is dropped (it stays cached).
    if (!s || text !== read(o.prompt) || !isActive()) return
    answer.value = { text, suggestions: s }
  }

  function schedule() {
    if (timer) clearTimeout(timer)
    timer = null
    const text = read(o.prompt)
    if (!isActive() || !text.trim()) { pending.value = null; return }
    const known = cache.get(text)
    if (known) { pending.value = null; answer.value = { text, suggestions: known }; return }
    pending.value = text
    timer = setTimeout(() => { void suggestNow() }, SUGGEST_DELAY_MS)
  }

  /** The wider kind of the words at [start, end) of `text` ("hairstyle" for "short bob"), for
      Add Variety; "" when there is nothing wider (`person`), null when it couldn't be asked
      (asked again next time). */
  function kindOf(text: string, start: number, end: number): Promise<string | null> {
    if (!isActive()) return Promise.resolve(null)
    const key = `${start}:${end}:${text}`
    let p = kinds.get(key)
    if (!p) {
      const myEpoch = epoch
      p = axios.post(`${getApiBase()}/prompt-programs/suggest-kind`, body({ prompt: text, start, end }), requestConfig())
        .then(({ data }) => {
          if (myEpoch !== epoch || !isActive()) {
            if (kinds.get(key) === p) kinds.delete(key)
            return null
          }
          return typeof data?.kind === 'string' ? data.kind.trim() : ''
        })
        .catch(() => {
          if (kinds.get(key) === p) kinds.delete(key)
          return null
        })
      kinds.set(key, p)
    }
    return p
  }

  if (o.session) {
    watch(() => read(o.session!), () => {
      resetCaches()
      schedule()
    })
  }
  watch(() => (currentProfileId.value ?? null) === ownerProfileId(), (matches) => {
    if (!matches) resetCaches()
  }, { flush: 'sync' })
  watch(() => [read(o.prompt), isActive()] as const, schedule, { immediate: true })

  onUnmounted(() => {
    epoch++
    if (timer) clearTimeout(timer)
  })

  return { answer, pending, suggestNow, kindOf, resetCaches }
}
