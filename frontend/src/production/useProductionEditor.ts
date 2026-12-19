// One editor's state: the last good timeline, the person's hand edits, the
// selection and the playhead. Every hand edit updates the draft at once,
// asks the server for the timeline it makes (the newest request wins), and
// saves the draft a moment later.
import { computed, inject, provide, reactive, shallowRef, type InjectionKey } from 'vue'
import type { Edits, Timeline, TimelineItem } from './types'
import { emptyEdits, editsSince, hasEdits, mergeEdits, sameEdits } from './edits'
import { allItems } from './timeline'
import * as api from './api'
import type { Player } from './player'

const DRAFT_SAVE_DELAY = 500

export interface EditorOptions {
  mediaId: () => number
  assetId: () => number | null
  chatId: () => number | string | null
}

export function createProductionEditor(opts: EditorOptions) {
  const state = reactive({
    timeline: null as Timeline | null,
    /** The program could not make a timeline; the last good one stays up. */
    error: null as { error: string; line?: number | null } | null,
    /** The server could not be reached. */
    failure: null as string | null,
    draft: emptyEdits() as Edits,
    loading: true,
    updating: false,
    saving: false,
    selected: null as string | null,
    focus: null as 'transition' | null,
    t: 0,
    playing: false,
    muted: false,
  })
  const player = shallowRef<Player | null>(null)

  const items = computed(() => allItems(state.timeline))
  const selectedItem = computed<TimelineItem | null>(() => items.value.find(i => i.id === state.selected) || null)
  const dirty = computed(() => hasEdits(state.draft))

  // ---- the timeline --------------------------------------------------------------------

  let inFlight = false
  let again = false
  let disposed = false
  async function refresh(): Promise<void> {
    if (inFlight) { again = true; return }
    inFlight = true
    state.updating = true
    try {
      do {
        again = false
        const sent = state.draft
        try {
          const res = await api.fetchTimeline(opts.mediaId(), sent)
          if (disposed) return
          state.failure = null
          if (again) continue
          if (res.ok) {
            state.error = null
            accept(res.timeline)
          } else {
            state.error = { error: res.error || 'Something went wrong', line: res.line ?? null }
          }
        } catch (error: any) {
          if (disposed) return
          if (again) continue
          state.failure = error?.response?.data?.detail || "Couldn't update the video"
        }
      } while (again)
    } finally {
      inFlight = false
      state.updating = false
    }
  }

  function accept(doc: Timeline) {
    state.timeline = doc
    if (state.selected && !allItems(doc).some(i => i.id === state.selected)) {
      state.selected = null
      state.focus = null
    }
    if (state.t > doc.duration) state.t = doc.duration
    player.value?.setTimeline(doc)
  }

  // ---- the draft -----------------------------------------------------------------------

  let draftTimer: ReturnType<typeof setTimeout> | null = null
  let editedDuringLoad: Edits | null = null

  async function load() {
    state.loading = true
    const assetId = opts.assetId()
    editedDuringLoad = emptyEdits()
    try {
      if (assetId != null) {
        const fetched = await api.fetchDraft(assetId)
        if (disposed) return
        // Edits made before the saved draft arrived win over it.
        state.draft = mergeEdits(fetched, editedDuringLoad)
      }
    } catch {
      /* No draft to resume: start clean. */
    } finally {
      editedDuringLoad = null
    }
    await refresh()
    state.loading = false
  }

  function storeDraft() {
    if (draftTimer) { clearTimeout(draftTimer); draftTimer = null }
    // A version being saved takes the draft with it; what follows is stored after.
    if (state.saving) return
    const assetId = opts.assetId()
    if (assetId == null) return
    const draft = state.draft
    const request = hasEdits(draft) ? api.saveDraft(assetId, draft) : api.deleteDraft(assetId)
    void request.catch(() => { if (!disposed) state.failure = "Couldn't keep your changes" })
  }

  function scheduleDraftSave() {
    if (draftTimer) clearTimeout(draftTimer)
    draftTimer = setTimeout(storeDraft, DRAFT_SAVE_DELAY)
  }

  /** Apply one hand edit: instant locally, then the timeline, then the stored draft. */
  function edit(change: (e: Edits) => Edits) {
    const before = state.draft
    const next = change(before)
    if (sameEdits(before, next)) return
    state.draft = next
    if (editedDuringLoad) editedDuringLoad = change(editedDuringLoad)
    void refresh()
    scheduleDraftSave()
  }

  function reset() {
    if (!hasEdits(state.draft)) return
    state.draft = emptyEdits()
    void refresh()
    storeDraft()
  }

  async function saveVersion(note = ''): Promise<api.SavedVersion | null> {
    if (state.saving || !hasEdits(state.draft)) return null
    if (draftTimer) { clearTimeout(draftTimer); draftTimer = null }
    const submitted = state.draft
    state.saving = true
    try {
      const saved = await api.saveVersion(opts.mediaId(), { edits: submitted, note, chat_id: opts.chatId() })
      // The server cleared the draft. Edits made while it rendered belong to the new version.
      const later = editsSince(state.draft, submitted)
      state.draft = later
      const assetId = opts.assetId()
      if (hasEdits(later) && assetId != null) await api.saveDraft(assetId, later).catch(() => {})
      return saved
    } finally {
      state.saving = false
    }
  }

  function dispose() {
    // Changes still waiting to be stored are stored now.
    if (draftTimer) storeDraft()
    disposed = true
    player.value?.destroy()
    player.value = null
  }

  // ---- selection and transport ---------------------------------------------------------

  function select(id: string | null, focus: 'transition' | null = null) {
    state.selected = id
    state.focus = id ? focus : null
  }

  function seek(t: number) {
    player.value?.seek(t)
    if (!player.value?.playing) state.t = Math.max(0, Math.min(t, state.timeline?.duration || 0))
  }

  function togglePlayback() { player.value?.toggle() }

  function setMuted(value: boolean) {
    state.muted = value
    if (player.value) player.value.muted = value
  }

  return {
    state, player, items, selectedItem, dirty,
    load, refresh, edit, reset, saveVersion, dispose, select, seek, togglePlayback, setMuted,
  }
}

export type ProductionEditor = ReturnType<typeof createProductionEditor>

const EDITOR_KEY: InjectionKey<ProductionEditor> = Symbol('productionEditor')
export const provideEditor = (editor: ProductionEditor) => provide(EDITOR_KEY, editor)
export function useEditor(): ProductionEditor {
  const editor = inject(EDITOR_KEY)
  if (!editor) throw new Error('useEditor outside a video timeline')
  return editor
}
