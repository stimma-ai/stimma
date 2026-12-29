/**
 * Everything the app holds about one contact sheet on screen: its content,
 * the user's review (answers and comments, stored on the server by component
 * id), what is new since they last looked, and the tile selection.
 *
 * The sheet's HTML is the agent's. The review is the user's, and outlives any
 * rewrite of the HTML because it is keyed by component id.
 */
import axios from 'axios'
import { computed, inject, onBeforeUnmount, provide, ref, shallowRef, watch, type ComputedRef, type InjectionKey, type Ref, type WritableComputedRef } from 'vue'
import { getApiBase } from '../../apiConfig'
import { useWebSocket } from '../../composables/useWebSocket'
import { addToast } from '../../composables/useToasts'
import { makeProfileKey } from '../../utils/storageKeys'
import { syncedStorage } from '../../utils/workspaceStore'
import { mediaIdOfRef, sheetMediaList, type SheetContent, type SheetMediaEntry, type SheetMember } from './sheetHtml'
import {
  SHEET_ANCHOR, isEmptyAnswer, parseLabels, parseRatingStyle, patchMediaReview, readMediaReview,
  type MediaReview, type RatingStyle,
} from './sheetReview'

export interface SheetComment {
  id: number
  anchor: string
  value: string
  author: { kind: string; name: string | null }
  created_at: string | null
  sent: boolean
}

export interface SheetAnswer {
  value: unknown
  sent: boolean
  /** The agent has seen some value for this answer, so clearing it is news. */
  wasSent: boolean
}

export interface CommentTarget {
  id: string
  label: string
  x: number
  y: number
  up?: boolean
  mediaId?: number | null
}

/** A choice option, seen from the picture it refers to. */
export interface SheetPick {
  choiceId: string
  value: string
  label: string
  question: string
  multiple: boolean
}

export interface SheetSlideshowRequest {
  list: SheetMediaEntry[]
  index: number
  sheet: SheetContext
}

/** Provided by ChatView: open the app's slideshow over a sheet's media. */
export const SHEET_SLIDESHOW: InjectionKey<(request: SheetSlideshowRequest) => void> = Symbol('sheetSlideshow')

export interface SheetContext {
  content: Ref<SheetContent | null>
  root: Ref<HTMLElement | null>
  assetId: ComputedRef<number | null>
  chatId: ComputedRef<number | null>
  readonly: ComputedRef<boolean>
  mediaList: ComputedRef<SheetMediaEntry[]>
  member(mediaId: number | null | undefined): SheetMember | null
  /** Width / height of a picture as it is shown. */
  ratioOf(mediaId: number | null | undefined): number
  /** The size a picture's uncropped thumbnail turned out to be. */
  measure(mediaId: number, width: number, height: number): void
  refOf(componentId: string): string | null
  // new since you looked
  /** Tiles marked new. The mark stays for the whole visit unless the picture is opened. */
  newIds: ComputedRef<Set<string>>
  /** New tiles not yet on screen this visit: what the jump-to-new pill points at. */
  unviewedIds: ComputedRef<Set<string>>
  newCount: ComputedRef<number>
  /** The pictures were opened: they stop being new right away. */
  markSeen(mediaIds?: number[]): void
  flashIds: Ref<string[]>
  /** Records el's pictures as seen once on screen for a moment; their marks clear next visit. Returns a stop function. */
  watchSeen(el: HTMLElement, mediaIds: () => number[]): () => void
  // selection
  selected: Ref<Set<string>>
  select(ids: readonly string[]): void
  /** The tiles with a thumb up, or four stars and more, in the sheet's order. */
  liked: ComputedRef<string[]>
  toggleSelect(id: string): void
  clearSelection(): void
  // review
  answers: Ref<Record<string, SheetAnswer>>
  comments: Ref<SheetComment[]>
  commentsFor(anchor: string): SheetComment[]
  setAnswer(anchor: string, value: unknown): void
  /** Choice options that refer to this picture. */
  picksFor(mediaId: number | null | undefined): SheetPick[]
  isPicked(choiceId: string, value: string): boolean
  togglePick(pick: Pick<SheetPick, 'choiceId' | 'value' | 'multiple'>): void
  /** Whether a picture is shown as a tile, so a choice needn't show it again. */
  hasTile(mediaId: number | null | undefined): boolean
  addComment(anchor: string, text: string): Promise<void>
  deleteComment(id: number): Promise<void>
  // What every picture takes without the agent adding anything.
  /** Where a picture's review is kept: the first tile that shows it. */
  anchorOf(mediaId: number | null | undefined): string | null
  ratingStyle(anchor: string): RatingStyle
  labelsFor(anchor: string): string[]
  /** Yes/no checks the agent tied to this picture with for=. */
  checksFor(anchor: string): Array<{ id: string; label: string }>
  /** Whether an id names a picture on the sheet. */
  isTile(id: unknown): boolean
  reviewOf(anchor: string): MediaReview
  setReview(anchor: string, patch: Parameters<typeof patchMediaReview>[1]): void
  toggleLabel(anchor: string, label: string): void
  /** Feedback on the sheet as a whole, sent with the review. */
  feedback: WritableComputedRef<string>
  pendingCount: ComputedRef<number>
  /** What is waiting to be sent, by kind. */
  pending: ComputedRef<{ ratings: number; answers: number; comments: number; feedback: number }>
  send(): Promise<void>
  sending: Ref<boolean>
  commentFor: Ref<CommentTarget | null>
  openSlideshow(componentId: string): void
  /** Open one picture large: at its tile if it has one, else on its own. */
  openMedia(mediaId: number, caption?: string): void
}

const SHEET_CONTEXT: InjectionKey<SheetContext> = Symbol('contactSheet')

export function useSheetContext(): SheetContext {
  const context = inject(SHEET_CONTEXT)
  if (!context) throw new Error('contact sheet components must render inside ContactSheetViewer')
  return context
}

function seenKey(assetId: number) {
  return makeProfileKey('contact-sheet', assetId, 'seen')
}

function readSeen(assetId: number): Set<number> | null {
  try {
    const raw = syncedStorage.getItem(seenKey(assetId))
    if (!raw) return null
    const parsed = JSON.parse(raw)
    return new Set<number>(Array.isArray(parsed?.media) ? parsed.media : [])
  } catch {
    return null
  }
}

function writeSeen(assetId: number, seen: Set<number>) {
  try {
    syncedStorage.setItem(seenKey(assetId), JSON.stringify({ media: [...seen].slice(-4000) }))
  } catch { /* ignore */ }
}

export function provideContactSheet(options: {
  mediaId: Ref<number | null>
  chatId: Ref<number | string | null | undefined>
  readonly?: Ref<boolean>
}): SheetContext {
  const content = shallowRef<SheetContent | null>(null)
  const root = shallowRef<HTMLElement | null>(null)
  const assetId = computed(() => content.value?.asset_id ?? null)
  const chatId = computed(() => {
    const value = Number(options.chatId.value)
    return Number.isFinite(value) && value > 0 ? value : null
  })
  const readonly = computed(() => assetId.value == null || !!options.readonly?.value)
  // Every tile, folded or not: what "new since you looked" counts.
  const mediaList = computed(() => (root.value ? sheetMediaList(root.value, null, true) : []))

  const refsById = computed(() => {
    const out: Record<string, string> = {}
    root.value?.querySelectorAll('stimma-media').forEach(el => { if (el.id) out[el.id] = el.getAttribute('ref') || '' })
    return out
  })

  function member(mediaId: number | null | undefined) {
    if (mediaId == null) return null
    return content.value?.members?.[String(mediaId)] ?? null
  }

  // A video's recorded size can be missing, or sideways for a rotated phone
  // clip. Its thumbnail shows the true shape, so that wins when they disagree.
  const measured = ref<Record<number, number>>({})
  function ratioOf(mediaId: number | null | undefined) {
    const known = mediaId == null ? undefined : measured.value[mediaId]
    if (known) return known
    const m = member(mediaId)
    return m?.width && m?.height ? m.width / m.height : 4 / 3
  }
  function measure(mediaId: number, width: number, height: number) {
    if (!width || !height) return
    const actual = width / height
    // Thumbnails round to whole pixels; only a real disagreement moves a tile.
    if (Math.abs(actual / ratioOf(mediaId) - 1) > 0.05) measured.value = { ...measured.value, [mediaId]: actual }
  }

  // -- new since you looked --------------------------------------------------
  // `seen` is stored as soon as a picture has been on screen. The marks come
  // from `marked`, which is what was seen when this visit began plus what was
  // opened since, so nothing disappears while you look.
  const seen = ref<Set<number> | null>(null)
  const marked = ref<Set<number> | null>(null)
  const flashIds = ref<string[]>([])
  watch(assetId, id => {
    if (id == null) { seen.value = null; marked.value = null; return }
    let stored = readSeen(id)
    if (!stored) {
      // First time this viewer opens the sheet: everything on it is the baseline.
      stored = new Set(mediaList.value.map(entry => entry.mediaId))
      writeSeen(id, stored)
    }
    seen.value = stored
    marked.value = new Set(stored)
  }, { immediate: true })
  const tilesNotIn = (known: Set<number> | null) => {
    const out = new Set<string>()
    if (!known) return out
    for (const [id, ref] of Object.entries(refsById.value)) {
      const mediaId = mediaIdOfRef(ref)
      if (mediaId != null && !known.has(mediaId)) out.add(id)
    }
    return out
  }
  const newIds = computed(() => tilesNotIn(marked.value))
  const unviewedIds = computed(() => tilesNotIn(seen.value))
  const newCount = computed(() => {
    if (!seen.value) return 0
    return mediaList.value.filter(entry => !seen.value!.has(entry.mediaId)).length
  })
  // Seen means on screen for a moment while the app is in front, not merely
  // rendered somewhere down the page.
  const SEEN_AFTER_MS = 1200
  function watchSeen(el: HTMLElement, mediaIds: () => number[]) {
    if (typeof IntersectionObserver === 'undefined') return () => {}
    let timer: ReturnType<typeof setTimeout> | null = null
    let onScreen = false
    const stop = () => { if (timer) { clearTimeout(timer); timer = null } }
    // The full dwell runs only while the tile is on screen and the app is in front.
    const arm = () => {
      stop()
      if (!onScreen || document.visibilityState !== 'visible') return
      timer = setTimeout(() => {
        timer = null
        const ids = mediaIds().filter(id => seen.value && !seen.value.has(id))
        if (ids.length) recordSeen(ids)
      }, SEEN_AFTER_MS)
    }
    const observer = new IntersectionObserver(([entry]) => {
      onScreen = !!entry?.isIntersecting
      arm()
    }, { threshold: 0.5 })
    observer.observe(el)
    document.addEventListener('visibilitychange', arm)
    return () => {
      observer.disconnect()
      document.removeEventListener('visibilitychange', arm)
      stop()
    }
  }
  function recordSeen(mediaIds: number[]) {
    if (assetId.value == null || !seen.value) return
    const next = new Set(seen.value)
    for (const id of mediaIds) next.add(id)
    seen.value = next
    writeSeen(assetId.value, next)
  }
  function markSeen(mediaIds?: number[]) {
    const ids = mediaIds ?? mediaList.value.map(entry => entry.mediaId)
    recordSeen(ids)
    if (!marked.value || ids.every(id => marked.value!.has(id))) return
    marked.value = new Set([...marked.value, ...ids])
  }

  // -- selection -------------------------------------------------------------
  const selected = ref<Set<string>>(new Set())
  function toggleSelect(id: string) {
    const next = new Set(selected.value)
    next.has(id) ? next.delete(id) : next.add(id)
    selected.value = next
  }
  function clearSelection() { selected.value = new Set() }
  function select(ids: readonly string[]) { selected.value = new Set(ids) }

  // -- review ----------------------------------------------------------------
  const dirty = new Map<string, { value: unknown; timer: ReturnType<typeof setTimeout> | null }>()
  const saving = new Map<string, Promise<void>>()
  const answers = ref<Record<string, SheetAnswer>>({})
  const comments = ref<SheetComment[]>([])
  const commentFor = ref<CommentTarget | null>(null)
  const sending = ref(false)
  const api = () => `${getApiBase()}/contact-sheets/${assetId.value}`

  async function loadReview() {
    if (assetId.value == null) {
      answers.value = {}
      comments.value = []
      return
    }
    try {
      const { data } = await axios.get(`${api()}/review`)
      const next: Record<string, SheetAnswer> = {}
      for (const [anchor, row] of Object.entries<any>(data.answers || {})) next[anchor] = { value: row.value, sent: row.sent, wasSent: !!row.was_sent }
      // What the user is still changing wins over what the server last had.
      for (const [anchor, entry] of dirty) next[anchor] = { ...(next[anchor] || { wasSent: false }), value: entry.value, sent: false }
      answers.value = next
      comments.value = (data.comments || []).map((row: any) => ({ ...row, value: String(row.value ?? '') }))
    } catch (error) {
      console.error('Failed to load the contact sheet review:', error)
    }
  }
  watch(assetId, loadReview, { immediate: true })

  const { on, off } = useWebSocket()
  const onReviewChanged = (data: { asset_id?: number }) => {
    if (data?.asset_id != null && data.asset_id === assetId.value) loadReview()
  }
  on('contact_sheet_review_changed', onReviewChanged)
  onBeforeUnmount(() => off('contact_sheet_review_changed', onReviewChanged))

  function commentsFor(anchor: string) {
    return comments.value.filter(c => c.anchor === anchor)
  }

  // Answers the server doesn't have yet, by anchor. An answer stays dirty
  // until a save of its current value succeeds, so a failed save is retried
  // by the next flush instead of being forgotten.

  function saveAnswer(anchor: string): Promise<void> {
    const entry = dirty.get(anchor)
    if (!entry) return saving.get(anchor) ?? Promise.resolve()
    if (entry.timer) { clearTimeout(entry.timer); entry.timer = null }
    const previous = saving.get(anchor) ?? Promise.resolve()
    const run = previous.catch(() => {}).then(async () => {
      await axios.put(`${api()}/review/answers/${encodeURIComponent(anchor)}`, { value: entry.value })
      // Only a save of the latest edit makes the answer clean. Each edit is a
      // new entry, so an older save of an equal value can't clear a newer one.
      if (dirty.get(anchor) === entry) dirty.delete(anchor)
    })
    saving.set(anchor, run)
    run.finally(() => { if (saving.get(anchor) === run) saving.delete(anchor) }).catch(() => {})
    return run
  }

  function setAnswer(anchor: string, value: unknown) {
    if (readonly.value) return
    const previous = answers.value[anchor]
    answers.value = { ...answers.value, [anchor]: { value, sent: false, wasSent: !!previous?.wasSent || !!previous?.sent } }
    const pending = dirty.get(anchor)
    if (pending?.timer) clearTimeout(pending.timer)
    const entry: { value: unknown; timer: ReturnType<typeof setTimeout> | null } = { value, timer: null }
    dirty.set(anchor, entry)
    // Free text settles before it's saved; everything else saves at once.
    entry.timer = setTimeout(() => {
      entry.timer = null
      saveAnswer(anchor).catch(error => {
        console.error('Failed to save a review answer:', error)
        addToast("Couldn't save your answer. It will be saved again when you send.", 'error')
      })
    }, typeof value === 'string' ? 400 : 0)
  }

  /** Save every answer the server doesn't have; rejects if any is still unsaved. */
  async function flushAnswers() {
    await Promise.allSettled([...dirty.keys()].map(saveAnswer))
    await Promise.allSettled([...saving.values()])
    if (dirty.size) throw new Error('an answer did not save')
  }

  async function addComment(anchor: string, text: string) {
    if (readonly.value || !text.trim()) return
    try {
      const { data } = await axios.post(`${api()}/review/comments`, { anchor, text })
      comments.value = [...comments.value, { ...data, value: String(data.value ?? '') }]
    } catch (error) {
      console.error('Failed to save a comment:', error)
      addToast("Couldn't save your comment. Try again.", 'error')
    }
  }

  async function deleteComment(id: number) {
    try {
      await axios.delete(`${api()}/review/comments/${id}`)
      comments.value = comments.value.filter(c => c.id !== id)
      await loadReview()
    } catch (error) {
      console.error('Failed to delete a comment:', error)
      addToast("Couldn't delete the comment. Try again.", 'error')
    }
  }

  // -- every picture's own review ---------------------------------------------
  const anchorsByMedia = computed(() => {
    const out = new Map<number, string>()
    root.value?.querySelectorAll('stimma-media, stimma-compare').forEach(el => {
      const mediaId = mediaIdOfRef(el.getAttribute('ref') || el.getAttribute('b'))
      if (mediaId != null && el.id && !out.has(mediaId)) out.set(mediaId, el.id)
    })
    return out
  })
  // A section's own rating= or labels= wins over the sheet's <stimma-review>.
  function setting(anchor: string, name: 'rating' | 'labels'): { value: string | null; section: boolean } {
    const body = root.value
    if (!body) return { value: null, section: false }
    const own = anchor ? body.querySelector(`[id="${CSS.escape(anchor)}"]`)?.closest(`stimma-section[${name}]`) : null
    return { value: (own ?? body.querySelector(`stimma-review[${name}]`))?.getAttribute(name) ?? null, section: !!own }
  }
  function ratingStyle(anchor: string): RatingStyle {
    // A rating the agent tied to this picture asks for stars, whatever its section says.
    if (tied.value.stars.has(anchor)) return 'stars'
    const { value, section } = setting(anchor, 'rating')
    return parseRatingStyle(value, section)
  }
  const tileIds = computed(() => {
    const out = new Set<string>()
    root.value?.querySelectorAll('stimma-media, stimma-compare').forEach(el => { if (el.id) out.add(el.id) })
    return out
  })
  // Checks and ratings tied to a picture, keyed by where that picture's review is kept.
  const tied = computed(() => {
    const checks = new Map<string, Array<{ id: string; label: string }>>()
    const stars = new Set<string>()
    root.value?.querySelectorAll('stimma-check[for], stimma-rating[for]').forEach(el => {
      const target = root.value!.querySelector(`[id="${CSS.escape(el.getAttribute('for') || '')}"]`)
      if (!target || !tileIds.value.has(target.id)) return
      const anchor = anchorsByMedia.value.get(mediaIdOfRef(target.getAttribute('ref') || target.getAttribute('b')) ?? -1) ?? target.id
      if (el.tagName === 'STIMMA-RATING') stars.add(anchor)
      else if (el.id) checks.set(anchor, [...(checks.get(anchor) || []), { id: el.id, label: (el.textContent || '').trim() || 'Yes' }])
    })
    return { checks, stars }
  })
  function reviewOf(anchor: string) {
    return readMediaReview(answers.value[anchor]?.value)
  }
  /** Tiles the person liked, sent or not, one for each picture. */
  const liked = computed(() => {
    const seen = new Set<string>()
    return [...tileIds.value].filter(id => {
      const anchor = anchorsByMedia.value.get(mediaIdOfRef(refsById.value[id] ?? null) ?? -1) ?? id
      const { thumb, stars } = reviewOf(anchor)
      if (seen.has(anchor) || !(thumb === 'up' || (stars ?? 0) >= 4)) return false
      seen.add(anchor)
      return true
    })
  })
  function setReview(anchor: string, patch: Parameters<typeof patchMediaReview>[1]) {
    if (anchor) setAnswer(anchor, patchMediaReview(reviewOf(anchor), patch))
  }
  function toggleLabel(anchor: string, label: string) {
    const current = reviewOf(anchor).labels ?? []
    setReview(anchor, { labels: current.includes(label) ? current.filter(l => l !== label) : [...current, label] })
  }
  const feedback = computed({
    get: () => {
      const value = answers.value[SHEET_ANCHOR]?.value
      return typeof value === 'string' ? value : ''
    },
    set: text => setAnswer(SHEET_ANCHOR, text),
  })

  // -- choices, from the picture's side ----------------------------------------
  const picksByMedia = computed(() => {
    const out = new Map<number, SheetPick[]>()
    root.value?.querySelectorAll('stimma-choice').forEach(choice => {
      if (!choice.id) return
      choice.querySelectorAll('stimma-option').forEach(option => {
        const mediaId = mediaIdOfRef(option.getAttribute('ref'))
        if (mediaId == null) return
        const label = (option.textContent || '').trim()
        const pick: SheetPick = {
          choiceId: choice.id,
          value: option.getAttribute('value') || label,
          label: label || option.getAttribute('value') || '',
          question: choice.getAttribute('label') || '',
          multiple: choice.hasAttribute('multiple'),
        }
        out.set(mediaId, [...(out.get(mediaId) || []), pick])
      })
    })
    return out
  })
  const tileMedia = computed(() => new Set(Object.values(refsById.value).map(mediaIdOfRef).filter((id): id is number => id != null)))
  function pickedValues(choiceId: string): string[] {
    const value = answers.value[choiceId]?.value
    return Array.isArray(value) ? value.map(String) : value ? [String(value)] : []
  }
  function isPicked(choiceId: string, value: string) {
    return pickedValues(choiceId).includes(value)
  }
  function togglePick({ choiceId, value, multiple }: Pick<SheetPick, 'choiceId' | 'value' | 'multiple'>) {
    const current = pickedValues(choiceId)
    if (multiple) {
      const next = new Set(current)
      next.has(value) ? next.delete(value) : next.add(value)
      setAnswer(choiceId, [...next])
    } else {
      setAnswer(choiceId, current[0] === value ? null : value)
    }
  }

  // An unsent answer is news if it says something, or if it takes back one
  // the agent already has.
  const pending = computed(() => {
    const out = { ratings: 0, answers: 0, comments: comments.value.filter(c => !c.sent).length, feedback: 0 }
    const tiles = tileIds.value
    for (const [anchor, answer] of Object.entries(answers.value)) {
      if (answer.sent || (isEmptyAnswer(answer.value) && !answer.wasSent)) continue
      if (anchor === SHEET_ANCHOR) out.feedback++
      else if (tiles.has(anchor)) out.ratings++
      else out.answers++
    }
    return out
  })
  const pendingCount = computed(() => pending.value.ratings + pending.value.answers + pending.value.comments + pending.value.feedback)

  async function send() {
    if (readonly.value || chatId.value == null || sending.value) return
    sending.value = true
    try {
      try {
        await flushAnswers()
      } catch (error) {
        console.error('Failed to save the review before sending:', error)
        addToast("Couldn't save your review, so it wasn't sent. Try again.", 'error')
        return
      }
      const { data } = await axios.post(`${api()}/review/send`, { chat_id: chatId.value })
      if (!data?.sent) addToast('Nothing new to send.', 'info')
      await loadReview()
    } catch (error) {
      console.error('Failed to send the review:', error)
      addToast("Couldn't send your review. Try again.", 'error')
    } finally {
      sending.value = false
    }
  }

  const openSheetSlideshow = inject(SHEET_SLIDESHOW, null)
  const context: SheetContext = {
    content, root, assetId, chatId, readonly, mediaList, member, ratioOf, measure,
    refOf: id => refsById.value[id] ?? null,
    newIds, unviewedIds, newCount, markSeen, flashIds, watchSeen,
    selected, toggleSelect, clearSelection, select, liked,
    answers, comments, commentsFor, setAnswer, addComment, deleteComment,
    picksFor: mediaId => (mediaId == null ? [] : picksByMedia.value.get(mediaId) ?? []),
    isPicked, togglePick,
    hasTile: mediaId => mediaId != null && tileMedia.value.has(mediaId),
    anchorOf: mediaId => (mediaId == null ? null : anchorsByMedia.value.get(mediaId) ?? null),
    ratingStyle,
    checksFor: anchor => tied.value.checks.get(anchor) ?? [],
    isTile: id => typeof id === 'string' && tileIds.value.has(id),
    labelsFor: anchor => parseLabels(setting(anchor, 'labels').value),
    reviewOf, setReview, toggleLabel, feedback,
    pendingCount, pending, send, sending,
    commentFor,
    openSlideshow(componentId: string) {
      if (!openSheetSlideshow) return
      const mediaId = mediaIdOfRef(refsById.value[componentId])
      // The slideshow walks what's open, plus the folded section you opened it from.
      const list = root.value ? sheetMediaList(root.value, componentId) : []
      const index = Math.max(0, list.findIndex(entry => entry.mediaId === mediaId))
      openSheetSlideshow({ list, index, sheet: context })
    },
    openMedia(mediaId: number, caption = '') {
      const tile = Object.entries(refsById.value).find(([, ref]) => mediaIdOfRef(ref) === mediaId)?.[0]
      if (tile) return context.openSlideshow(tile)
      openSheetSlideshow?.({ list: [{ id: '', ref: String(mediaId), mediaId, caption, section: '' }], index: 0, sheet: context })
    },
  }
  provide(SHEET_CONTEXT, context)
  return context
}
