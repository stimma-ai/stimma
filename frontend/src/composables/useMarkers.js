import { reportActionError } from './useToasts'
import { ref, computed } from 'vue'
import { useMediaApi } from './useMediaApi'
import { useWebSocket } from './useWebSocket'

// Shared singleton state for markers
const availableMarkers = ref([])
const mediaMarkers = ref({}) // { [mediaId]: Marker[] }
const isInitialized = ref(false)
const isInitializing = ref(false)

// WebSocket unsubscribers (registered per init)
let wsUnsubscribers = []

// Bumped on a profile switch; reads begun before it are for the old profile.
let generation = 0
// Coalesce concurrent loadMarkersForMedia calls within the same frame into one
// batch POST request, preventing 80-message chats from firing 80 marker POSTs.
const pendingMarkerIds = new Set()
const inFlightMarkerPromises = new Map() // mediaId -> Promise<void>
let markerFlushTimer = null
let markerWaiters = []

async function flushPendingMarkers() {
  markerFlushTimer = null
  const waiters = markerWaiters
  markerWaiters = []
  const batchIds = [...pendingMarkerIds].filter(id => !(id in mediaMarkers.value) && !inFlightMarkerPromises.has(id))
  pendingMarkerIds.clear()

  if (batchIds.length === 0) {
    for (const resolve of waiters) resolve()
    return
  }

  const readFor = generation
  const batchPromise = (async () => {
    try {
      const response = await fetch('/api/media/markers/batch-get', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(batchIds)
      })
      if (response.ok) {
        const markersByMedia = await response.json()
        if (readFor !== generation) return
        if (markersByMedia && typeof markersByMedia === 'object' && !Array.isArray(markersByMedia)) {
          mediaMarkers.value = {
            ...mediaMarkers.value,
            ...markersByMedia
          }
        }
      }
    } catch (err) {
      console.error('Failed to load markers for media:', err)
    } finally {
      for (const id of batchIds) {
        if (inFlightMarkerPromises.get(id) === batchPromise) {
          inFlightMarkerPromises.delete(id)
        }
      }
    }
  })()

  for (const id of batchIds) {
    inFlightMarkerPromises.set(id, batchPromise)
  }

  try {
    await batchPromise
  } finally {
    for (const resolve of waiters) resolve()
  }
}
// The generation whose catalog was read; behind `generation` until a read lands
// (a PIN-locked profile's read fails until unlock, and init reads again).
let catalogGeneration = -1
let readMarkerCatalog = null

async function refreshAvailableMarkers() {
  const readFor = generation
  const markers = await readMarkerCatalog()
  if (readFor !== generation) return
  availableMarkers.value = markers
  catalogGeneration = readFor
}

// One catalog read per profile generation; callers for the same profile join it,
// and one begun for an older profile never stands in for the current one.
let catalogRead = null
let catalogReadFor = -1
function readCatalog() {
  if (catalogRead && catalogReadFor === generation) return catalogRead
  catalogReadFor = generation
  const read = refreshAvailableMarkers().finally(() => {
    if (catalogRead === read) catalogRead = null
  })
  catalogRead = read
  return read
}

let onWebSocketEvent = null
// Set once anything has asked for markers; a profile switch then loads them again.
let wanted = false
let subscribed = false

// Subscribes once, and reads the current profile's catalog unless it's read
// already (a locked profile's read fails until unlock, and the next call reads).
async function initMarkers() {
  if (isInitialized.value && catalogGeneration === generation) return
  isInitializing.value = true

  try {
    // Load available markers
    await readCatalog()
    // Ready only for the profile whose catalog is in hand.
    if (catalogGeneration === generation) isInitialized.value = true
    if (subscribed) return
    subscribed = true

    // Subscribe to WebSocket events for real-time marker changes
    if (wsUnsubscribers.length === 0) {
      // Individual media marker updates
      wsUnsubscribers.push(onWebSocketEvent('media_updated', (data) => {
        const { media_id, fields, media } = data
        if (!media_id || !media) return

        // Update markers if that's what changed
        if (fields.includes('markers')) {
          mediaMarkers.value = {
            ...mediaMarkers.value,
            [media_id]: media.markers || []
          }
        }
      }))

      // Bulk auto-marker sync (from folder settings change)
      // Clear cache and notify views to refresh visible markers
      wsUnsubscribers.push(onWebSocketEvent('auto_markers_synced', (data) => {
        console.log('[useMarkers] Auto-markers synced, clearing cache', data)
        mediaMarkers.value = {}
        // Dispatch event so views can reload markers for visible items
        window.dispatchEvent(new CustomEvent('auto-markers-synced'))
      }))
    }

    // Listen for marker definition changes (icon, color, name edits)
    window.addEventListener('markers-changed', () => {
      refreshAvailableMarkers().catch(err => console.error('Failed to load markers:', err))
    })
  } catch (err) {
    console.error('Failed to initialize markers:', err)
  } finally {
    isInitializing.value = false
  }
}

if (typeof window !== 'undefined') {
  window.addEventListener('profile-changed', () => {
    generation++
    mediaMarkers.value = {}
    availableMarkers.value = []
    isInitialized.value = false
    pendingMarkerIds.clear()
    inFlightMarkerPromises.clear()
    if (markerFlushTimer !== null) {
      clearTimeout(markerFlushTimer)
      markerFlushTimer = null
    }
    const waiters = markerWaiters
    markerWaiters = []
    for (const resolve of waiters) resolve()
    if (wanted) void initMarkers()
  })
}

// Note: markers_updated WebSocket handler in useWebSocket.js dispatches 'markers-changed'
// browser events which we listen for in init() to refresh availableMarkers

/**
 * Composable for managing markers on media items.
 * Uses shared singleton state so all components see the same marker data.
 * Subscribes to WebSocket events for real-time updates.
 */
export function useMarkers() {
  const { getMarkers, addMarkerToMedia, removeMarkerFromMedia } = useMediaApi()
  const { on } = useWebSocket()
  readMarkerCatalog ??= getMarkers
  onWebSocketEvent ??= on

  // Initialize markers system (shared across all uses).
  function init() {
    wanted = true
    return initMarkers()
  }

  // Load markers for specific media IDs (coalesced into a single batch request)
  async function loadMarkersForMedia(mediaIds) {
    if (!mediaIds || mediaIds.length === 0) return

    // Filter out media IDs we already have markers for
    const missingIds = [...new Set(mediaIds.filter(id => id != null && !(id in mediaMarkers.value)))]
    if (missingIds.length === 0) return

    const waits = []
    let needsSchedule = false
    for (const id of missingIds) {
      const existing = inFlightMarkerPromises.get(id)
      if (existing) {
        waits.push(existing)
      } else {
        pendingMarkerIds.add(id)
        needsSchedule = true
      }
    }

    if (needsSchedule) {
      waits.push(new Promise((resolve) => {
        markerWaiters.push(resolve)
        if (markerFlushTimer === null) {
          markerFlushTimer = setTimeout(() => { void flushPendingMarkers() }, 16)
        }
      }))
    }

    await Promise.all(waits)
  }

  // Get markers for a specific media item (reactive)
  function getMarkersForMedia(mediaId) {
    return computed(() => mediaMarkers.value[mediaId] || [])
  }

  // Check if media has a specific marker
  function hasMarker(mediaId, markerId) {
    const markers = mediaMarkers.value[mediaId] || []
    return markers.some(m => m.id === markerId)
  }

  // Toggle a marker on a media item
  async function toggleMarker(mediaId, marker) {
    const has = hasMarker(mediaId, marker.id)
    const currentMarkers = mediaMarkers.value[mediaId] || []
    const madeFor = generation

    try {
      if (has) {
        await removeMarkerFromMedia(mediaId, marker.id)
        if (madeFor !== generation) return
        mediaMarkers.value = {
          ...mediaMarkers.value,
          [mediaId]: currentMarkers.filter(m => m.id !== marker.id)
        }
      } else {
        await addMarkerToMedia(mediaId, marker.id)
        if (madeFor !== generation) return
        mediaMarkers.value = {
          ...mediaMarkers.value,
          [mediaId]: [...currentMarkers, marker]
        }
      }
    } catch (err) {
      reportActionError("Couldn't update marker.", err)
    }
  }

  // Set markers for a media item (used when loading from API response)
  function setMarkersForMedia(mediaId, markers) {
    mediaMarkers.value = {
      ...mediaMarkers.value,
      [mediaId]: markers || []
    }
  }

  return {
    // State (reactive)
    availableMarkers,
    mediaMarkers,
    isInitialized,

    // Methods
    init,
    loadMarkersForMedia,
    getMarkersForMedia,
    hasMarker,
    toggleMarker,
    setMarkersForMedia
  }
}
