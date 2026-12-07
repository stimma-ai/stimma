import { onScopeDispose, ref, watch, type Ref } from 'vue'
import { cleanSuggestions, type Suggestions } from '../utils/promptSuggestions.ts'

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

export interface PromptSuggestionsRuntime {
  currentProfileId: Ref<string | null | undefined>
  initialProfileId: string | null
  post: (path: string, payload: Record<string, unknown>, config: Record<string, unknown>) => Promise<{ data: any }>
}

const read = <T>(v: Ref<T> | (() => T)) => (typeof v === 'function' ? (v as () => T)() : v.value)

export function createPromptSuggestions(o: PromptSuggestionsOptions, runtime: PromptSuggestionsRuntime) {
  const { currentProfileId, initialProfileId, post } = runtime
  const ownerProfileId = () => (o.profileId !== undefined ? (o.profileId() ?? null) : initialProfileId)
  const isActive = () => read(o.active) && (currentProfileId.value ?? null) === ownerProfileId()

  /** The latest answer, and the exact text it is for. */
  const answer = ref<{ text: string; suggestions: Suggestions } | null>(null)
  /** The text an answer is on its way for (waiting out the pause, or asked): chips show a
      placeholder meanwhile. */
  const pending = ref<string | null>(null)

  const cache = new Map<string, Suggestions>()
  let requestSeq = 0
  let activeRequestId = 0
  let currentInFlight: { id: number; text: string; promise: Promise<Suggestions | null> } | null = null
  const kinds = new Map<string, Promise<string | null>>()
  let timer: ReturnType<typeof setTimeout> | null = null
  let epoch = 0

  const body = (extra: Record<string, unknown>) => ({ ...(o.context?.() || {}), ...extra })
  const requestConfig = () => ({ profileId: ownerProfileId() ?? '' } as Record<string, unknown>)

  function resetCaches() {
    epoch++
    activeRequestId = ++requestSeq
    if (timer) { clearTimeout(timer); timer = null }
    cache.clear()
    currentInFlight = null
    kinds.clear()
    answer.value = null
    pending.value = null
  }

  function fetchFor(text: string): { id: number; promise: Promise<Suggestions | null> } {
    if (!isActive()) return { id: 0, promise: Promise.resolve(null) }
    const known = cache.get(text)
    if (known) {
      const id = ++requestSeq
      activeRequestId = id
      currentInFlight = null
      return { id, promise: Promise.resolve(known) }
    }
    if (currentInFlight && currentInFlight.text === text) {
      return { id: currentInFlight.id, promise: currentInFlight.promise }
    }
    const myEpoch = epoch
    const id = ++requestSeq
    activeRequestId = id
    const prev = o.previous?.()
    const previous = prev ? { phrases: prev.phrases.map(p => ({ text: p.text, way: p.way, kind: p.kind, mode: p.mode, label: p.label })), adds: prev.adds.map(a => a.key) } : undefined
    const p = post('/prompt-programs/suggest', body({ prompt: text, previous }), requestConfig())
      .then(({ data }) => {
        if (myEpoch !== epoch || id !== activeRequestId || !isActive() || data?.canceled) return null
        const s = cleanSuggestions(data)
        cache.set(text, s)
        return s
      })
      .catch(() => null)
      .finally(() => { if (currentInFlight?.id === id) currentInFlight = null })
    currentInFlight = { id, text, promise: p }
    return { id, promise: p }
  }

  /** Ask now for the prompt as it stands. */
  async function suggestNow() {
    if (timer) { clearTimeout(timer); timer = null }
    const text = read(o.prompt)
    if (!isActive() || !text.trim()) {
      activeRequestId = ++requestSeq
      currentInFlight = null
      pending.value = null
      return
    }
    const myEpoch = epoch
    pending.value = text
    const { id, promise } = fetchFor(text)
    const s = await promise
    if (myEpoch !== epoch || id !== activeRequestId) return
    if (pending.value === text) pending.value = null
    // A late answer for text that has changed since is dropped (it stays cached).
    if (!s || text !== read(o.prompt) || !isActive()) return
    answer.value = { text, suggestions: s }
  }

  function schedule() {
    if (timer) clearTimeout(timer)
    timer = null
    const text = read(o.prompt)
    if (!isActive() || !text.trim()) {
      activeRequestId = ++requestSeq
      currentInFlight = null
      pending.value = null
      return
    }
    const known = cache.get(text)
    if (known) {
      activeRequestId = ++requestSeq
      currentInFlight = null
      pending.value = null
      answer.value = { text, suggestions: known }
      return
    }
    if (currentInFlight?.text !== text) {
      activeRequestId = ++requestSeq
      currentInFlight = null
    }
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
      p = post('/prompt-programs/suggest-kind', body({ prompt: text, start, end }), requestConfig())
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

  onScopeDispose(() => {
    epoch++
    if (timer) clearTimeout(timer)
  })

  return { answer, pending, suggestNow, kindOf, resetCaches }
}
