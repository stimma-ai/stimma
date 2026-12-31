import { computed, effectScope, reactive, unref, watch, type Ref } from 'vue'
import { onEditorSaved } from '../imageEditor/stack/editorSaves'
import { makeStorageKey } from '../utils/storageKeys'
import { docKeyFor, isServerMode, syncedStorage } from '../utils/workspaceStore'

interface ChatDraft {
  text: string
  attachments: any[]
  /** Photos still uploading into this draft; this device only, never saved. */
  uploading?: number
  /** Selected media IDs recalled from a queued message via Alt+Up; in-memory only. */
  recalledSelectedMediaIds?: number[] | null
  /** Pinned artifact revision recalled from a queued message via Alt+Up; in-memory only. */
  recalledArtifactContext?: Record<string, any> | null
}

// Drafts belong to conversations, not mounted views. Keep the reactive object
// stable so sidebar drops and embedded/standalone composers share one draft.
const drafts = new Map<string, ChatDraft>()
const DRAFT_SYNC_DELAY_MS = 1000
let applyingRemote = false

if (typeof window !== 'undefined') {
  window.addEventListener('workspace-loaded', () => {
    for (const [key, state] of drafts) {
      if (isServerMode() && docKeyFor(key) === null) continue
      let next: Partial<ChatDraft> = {}
      try { next = JSON.parse(syncedStorage.getItem(key) || '{}') || {} } catch { continue }
      applyingRemote = true
      state.text = typeof next.text === 'string' ? next.text : ''
      state.attachments = Array.isArray(next.attachments) ? next.attachments.filter(a => a && typeof a === 'object') : []
      applyingRemote = false
    }
  })
}

// An image attached while its edits were still open in the editor: a later save
// replaces that picture, so the attachment moves on to the one that did.
onEditorSaved(({ previousMediaId, mediaId, replaced }) => {
  if (!replaced) return
  for (const state of drafts.values()) {
    if (!state.attachments.some(a => a.media_id === previousMediaId)) continue
    state.attachments = state.attachments
      .filter(a => a.media_id !== mediaId)
      .map(a => a.media_id === previousMediaId ? { media_id: mediaId } : a)
  }
})

export function getChatDraft(chatId: string | number): ChatDraft {
  const key = makeStorageKey('chat', chatId, 'draft')
  let draft = drafts.get(key)
  if (draft) return draft
  let saved: Partial<ChatDraft> = {}
  try {
    saved = JSON.parse(syncedStorage.getItem(key) || '{}') || {}
  } catch { /* An unreadable draft must not prevent opening a chat. */ }
  draft = reactive({
    text: typeof saved.text === 'string' ? saved.text : '',
    attachments: Array.isArray(saved.attachments) ? saved.attachments.filter(a => a && typeof a === 'object') : [],
  })
  drafts.set(key, draft)
  const state = draft
  // A draft follows you to other clients, and sending clears it everywhere.
  syncedStorage.subscribe(key, (value) => {
    let next: Partial<ChatDraft> = {}
    try { next = JSON.parse(value || '{}') || {} } catch { return }
    applyingRemote = true
    state.text = typeof next.text === 'string' ? next.text : ''
    state.attachments = Array.isArray(next.attachments) ? next.attachments : []
    applyingRemote = false
  })
  // Detached from the first view's lifecycle; drops may arrive with no view.
  effectScope(true).run(() => watch(state, () => {
    try {
      applyingRemote || (!state.text && !state.attachments.length
        ? syncedStorage.removeItem(key)
        : syncedStorage.setItem(key, JSON.stringify({ text: state.text, attachments: state.attachments }), { delayMs: DRAFT_SYNC_DELAY_MS }))
    } catch { /* Keep the in-memory draft even if browser storage is full. */ }
  }, { deep: true, flush: 'sync' }))
  return state
}

export function useChatDraft(chatId: Ref<string | number | null>) {
  const empty = reactive<ChatDraft>({ text: '', attachments: [] })
  const draft = computed(() => {
    const id = unref(chatId)
    return id == null ? empty : getChatDraft(id)
  })
  const text = computed({ get: () => draft.value.text, set: value => { draft.value.text = value } })
  const attachments = computed({ get: () => draft.value.attachments, set: value => { draft.value.attachments = value } })
  return { draft, text, attachments }
}
