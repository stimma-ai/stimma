import { ref } from 'vue'
import { useMediaApi } from './useMediaApi'
import { useWebSocket } from './useWebSocket'
import { getCurrentProfileId } from './useProfile'

// Shared singleton state for media state (auto_delete_at, deleted_at, file_format)
const mediaState = ref({}) // { [mediaId]: { auto_delete_at, deleted_at, file_format } }
const isInitialized = ref(false)

// WebSocket unsubscribers
let wsUnsubscribers = []

// Generation counter bumped on profile switches so in-flight batches for an
// older profile never overwrite the new profile's state.
let stateGeneration = 0
// Coalesce concurrent loadStateForMedia calls (e.g. 80 chat items mounting in
// one frame) into a single batch HTTP request and a single reactive update.
const pendingStateIds = new Set()
const inFlightStatePromises = new Map() // mediaId -> Promise<void>
let stateFlushTimer = null
let stateWaiters = []
let fetchBatchFn = null

if (typeof window !== 'undefined') {
  window.addEventListener('profile-changed', () => {
    stateGeneration++
    mediaState.value = {}
    pendingStateIds.clear()
    inFlightStatePromises.clear()
    if (stateFlushTimer !== null) {
      clearTimeout(stateFlushTimer)
      stateFlushTimer = null
    }
    const waiters = stateWaiters
    stateWaiters = []
    for (const resolve of waiters) resolve()
  })
}

async function flushPendingMediaState() {
  stateFlushTimer = null
  const waiters = stateWaiters
  stateWaiters = []
  const batchIds = [...pendingStateIds].filter(id => !mediaState.value[id]?.file_hash && !inFlightStatePromises.has(id))
  pendingStateIds.clear()

  if (batchIds.length === 0 || !fetchBatchFn) {
    for (const resolve of waiters) resolve()
    return
  }

  const gen = stateGeneration
  const batchPromise = (async () => {
    try {
      const itemsMap = await fetchBatchFn(batchIds, { includeTrashed: true })
      if (gen !== stateGeneration) return
      const updates = {}
      for (const mediaId of batchIds) {
        const media = itemsMap.get(Number(mediaId))
        if (!media) continue
        updates[mediaId] = {
          ...mediaState.value[mediaId],
          auto_delete_at: media.expires_at ?? media.auto_delete_at,
          deleted_at: media.deleted_at,
          file_format: media.file_format,
          asset_id: media.asset_id,
          // Pixel facts let chat pick a delivery tier (see utils/imageTiers).
          file_hash: media.file_hash,
          width: media.width,
          height: media.height,
          file_size: media.file_size,
          // Lets an audio clip show its length before any of it loads.
          duration: media.duration,
        }
      }
      if (Object.keys(updates).length > 0) {
        mediaState.value = { ...mediaState.value, ...updates }
      }
    } catch (error) {
      console.error('Error fetching media state batch:', error)
    } finally {
      for (const id of batchIds) {
        if (inFlightStatePromises.get(id) === batchPromise) {
          inFlightStatePromises.delete(id)
        }
      }
    }
  })()

  for (const id of batchIds) {
    inFlightStatePromises.set(id, batchPromise)
  }

  try {
    await batchPromise
  } finally {
    for (const resolve of waiters) resolve()
  }
}

/**
 * Composable for tracking media state (auto_delete_at, deleted_at).
 * Uses shared singleton state so all components see the same data.
 * Subscribes to WebSocket events for real-time updates.
 */
export function useMediaState() {
  const { getMediaItemsBatch } = useMediaApi()
  const { on: onWebSocketEvent } = useWebSocket()
  fetchBatchFn = getMediaItemsBatch

  // Initialize WebSocket subscriptions (called once, shared across all uses)
  function init() {
    if (isInitialized.value) return
    isInitialized.value = true

    // Subscribe to media_deleted event
    wsUnsubscribers.push(
      onWebSocketEvent('media_deleted', (data) => {
        const { media_id } = data
        if (!media_id) return

        // Mark as trashed
        mediaState.value = {
          ...mediaState.value,
          [media_id]: {
            ...mediaState.value[media_id],
            deleted_at: new Date().toISOString()
          }
        }
      })
    )

    // Subscribe to media_bulk_deleted event
    wsUnsubscribers.push(
      onWebSocketEvent('media_bulk_deleted', (data) => {
        const { media_ids } = data
        if (!media_ids) return

        const updates = {}
        for (const media_id of media_ids) {
          updates[media_id] = {
            ...mediaState.value[media_id],
            deleted_at: new Date().toISOString()
          }
        }
        mediaState.value = { ...mediaState.value, ...updates }
      })
    )

    // Subscribe to media_restored event
    wsUnsubscribers.push(
      onWebSocketEvent('media_restored', (data) => {
        const { media_id } = data
        if (!media_id) return

        // Clear deleted_at
        mediaState.value = {
          ...mediaState.value,
          [media_id]: {
            ...mediaState.value[media_id],
            deleted_at: null
          }
        }
      })
    )

    // Generic Media updates carry payload metadata. Only consume lifecycle
    // values when the event explicitly says they changed; otherwise an inert
    // Media auto_delete_at=null must not overwrite Asset.expires_at.
    wsUnsubscribers.push(
      onWebSocketEvent('media_updated', (data) => {
        const { media_id, media, fields = [] } = data
        if (!media_id || !media) return

        const lifecycle = {}
        if (fields.includes('expires_at') || fields.includes('auto_delete_at')) {
          lifecycle.auto_delete_at = media.expires_at ?? media.auto_delete_at ?? null
        }
        if (fields.includes('deleted_at')) {
          lifecycle.deleted_at = media.deleted_at ?? null
        }
        mediaState.value = {
          ...mediaState.value,
          [media_id]: {
            ...mediaState.value[media_id],
            ...lifecycle,
            asset_id: media.asset_id ?? mediaState.value[media_id]?.asset_id
          }
        }
      })
    )

    // Subscribe to auto_delete_removed event (when items are collected/tagged/marked)
    wsUnsubscribers.push(
      onWebSocketEvent('auto_delete_removed', (data) => {
        const { media_id } = data
        if (!media_id) return

        // Clear auto_delete_at
        mediaState.value = {
          ...mediaState.value,
          [media_id]: {
            ...mediaState.value[media_id],
            auto_delete_at: null
          }
        }
      })
    )

    const updateAssetLifecycle = (data, patch) => {
      const currentProfile = getCurrentProfileId()
      if (data.profile_id && data.profile_id !== currentProfile) return
      const assetIds = new Set(
        data.asset_ids || (data.asset_id ? [data.asset_id] : [])
      )
      if (!assetIds.size) return
      const updates = {}
      for (const [mediaId, state] of Object.entries(mediaState.value)) {
        if (assetIds.has(state?.asset_id)) {
          updates[mediaId] = { ...state, ...patch }
        }
      }
      if (Object.keys(updates).length) {
        mediaState.value = { ...mediaState.value, ...updates }
      }
    }
    const trashedPatch = () => ({ auto_delete_at: null, deleted_at: new Date().toISOString() })
    wsUnsubscribers.push(onWebSocketEvent('asset_trashed', data => updateAssetLifecycle(data, trashedPatch())))
    wsUnsubscribers.push(onWebSocketEvent('asset_deleted', data => updateAssetLifecycle(data, trashedPatch())))
    wsUnsubscribers.push(onWebSocketEvent('assets_trashed', data => updateAssetLifecycle(data, trashedPatch())))
    wsUnsubscribers.push(onWebSocketEvent('asset_identity_deleted', data => updateAssetLifecycle(data, trashedPatch())))
    wsUnsubscribers.push(onWebSocketEvent('asset_restored', data => updateAssetLifecycle(data, { deleted_at: null })))
    wsUnsubscribers.push(onWebSocketEvent('assets_restored', data => updateAssetLifecycle(data, { deleted_at: null })))
  }

  // Load state for specific media IDs (coalesced into a single batch request)
  async function loadStateForMedia(mediaIds) {
    if (!mediaIds || mediaIds.length === 0) return

    // Filter out media IDs we already have complete state for
    // An entry without file_hash came from a partial update: still missing.
    const missingIds = [...new Set(mediaIds.filter(id => id != null && !mediaState.value[id]?.file_hash))]
    if (missingIds.length === 0) return

    const waits = []
    let needsSchedule = false
    for (const id of missingIds) {
      const existing = inFlightStatePromises.get(id)
      if (existing) {
        waits.push(existing)
      } else {
        pendingStateIds.add(id)
        needsSchedule = true
      }
    }

    if (needsSchedule) {
      waits.push(new Promise((resolve) => {
        stateWaiters.push(resolve)
        if (stateFlushTimer === null) {
          stateFlushTimer = setTimeout(() => { void flushPendingMediaState() }, 16)
        }
      }))
    }

    await Promise.all(waits)
  }

  // Get state for a specific media item
  function getStateForMedia(mediaId) {
    return mediaState.value[mediaId] || null
  }

  // Update state for a media item (used when loading from API response)
  function setStateForMedia(mediaId, state) {
    mediaState.value = {
      ...mediaState.value,
      [mediaId]: state
    }
  }

  return {
    // State (reactive)
    mediaState,
    isInitialized,

    // Methods
    init,
    loadStateForMedia,
    getStateForMedia,
    setStateForMedia
  }
}
