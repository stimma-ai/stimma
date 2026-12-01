/**
 * Composable for handling native file drag-out through the desktop bridge.
 *
 * Native file drag-out requires actual file system paths.
 */

import { useMultiDevice } from './useMultiDevice'
import { addToast } from './useToasts'
import { ref } from 'vue'
import { useMediaApi } from './useMediaApi'
import { getApiBase, isDesktop as checkIsDesktop, initApiConfig } from '../apiConfig'
import { desktop } from '../desktop'
import { getCurrentDbGuid } from './useProfile'
import { shouldPrewarmDragSnapshot } from '../utils/mediaCache'

const { isRemote, activeDeviceId } = useMultiDevice()

// Module-level state
const isDesktop = ref(false)
let initPromise: Promise<void> | null = null
let initComplete = false

/**
 * Initialize desktop detection after API configuration.
 * Uses the same detection method as apiConfig.js for reliability.
 */
async function initDesktop(): Promise<void> {
  if (initComplete) return
  if (initPromise) return initPromise

  initPromise = (async () => {
    try {
      // Wait for API configuration before resolving local file paths
      await initApiConfig()

      // Use the reliable sync check from apiConfig
      if (!checkIsDesktop()) {
        console.log('[useDesktopDrag] Not in desktop environment')
        isDesktop.value = false
        initComplete = true
        return
      }

      isDesktop.value = true
      console.log('[useDesktopDrag] Desktop drag initialized successfully')
    } catch (e) {
      console.log('[useDesktopDrag] Desktop drag init failed:', e)
      isDesktop.value = false
    } finally {
      initComplete = true
    }
  })()

  return initPromise
}

/**
 * Fetch thumbnail path from backend for drag preview
 */
async function getThumbnailPath(mediaId: number): Promise<string | null> {
  try {
    if (isRemote.value) return null
    const dbGuid = getCurrentDbGuid()
    if (!dbGuid) return null

    const response = await fetch(`${getApiBase()}/db/${dbGuid}/media/${mediaId}/thumbnail-path?size=128`)
    if (!response.ok) return null

    const data = await response.json()
    return data.path || null
  } catch (e) {
    console.error('[useDesktopDrag] Failed to get thumbnail path:', e)
    return null
  }
}

/**
 * Start a native drag operation with file paths
 */
async function startNativeDrag(items: string[], previewPath?: string): Promise<void> {
  if (!isDesktop.value) {
    throw new Error('Desktop bridge not initialized')
  }

  console.log('[useDesktopDrag] Starting drag with items:', items, 'preview:', previewPath)
  await desktop.startNativeDrag(items, previewPath)
}

// Initialize on module load (non-blocking)
initDesktop()

// Cache for media file paths (mediaId -> file_path)
const filePathCache = new Map<number, string>()

// Cache for resolved drag-preview thumbnail paths (mediaId -> fs path).
// Populated lazily in the background so the native drag itself never has to
// wait on a thumbnail fetch (see handleDragStart).
const thumbnailPathCache = new Map<number, string>()

// Paths expire before the disk cache's ten-minute eviction grace. Include
// the profile GUID: media IDs alone are not unique across profiles.
const snapshotPathCache = new Map<string, { path: string; expires: number }>()
const snapshotRequests = new Map<string, Promise<string | null>>()
const SNAPSHOT_PATH_TTL_MS = 5 * 60 * 1000
let dragCacheGeneration = 0

function clearLocalDragCaches(): void {
  dragCacheGeneration += 1
  snapshotPathCache.clear()
  snapshotRequests.clear()
  filePathCache.clear()
  thumbnailPathCache.clear()
}

if (typeof window !== 'undefined') {
  desktop.onDragCacheCleared(() => {
    clearLocalDragCaches()
  })
  window.addEventListener('profile-will-change', clearLocalDragCaches)
  window.addEventListener('profile-changed', clearLocalDragCaches)
}

function snapshotKey(mediaId: number): string {
  return `${activeDeviceId.value}:${getApiBase()}:${getCurrentDbGuid()}:${mediaId}`
}

function cachedSnapshotPath(mediaId: number): string | undefined {
  const key = snapshotKey(mediaId)
  const cached = snapshotPathCache.get(key)
  if (cached && cached.expires > Date.now()) return cached.path
  snapshotPathCache.delete(key)
  return undefined
}

/**
 * Resolve (and cache) the filesystem path to a metadata-embedded snapshot
 * for a given media item.
 *
 * Pipeline (hybrid): backend prepares the A1111 string + Stimma JSON (and,
 * for JPEG, the EXIF block via piexif.dump). The Rust `embed_metadata`
 * command then splices those into the source file at byte level (no pixel
 * decode/re-encode). Returns null on any failure — caller falls back to the
 * original file path.
 */
async function getExportableSnapshotPath(mediaId: number): Promise<string | null> {
  const cached = cachedSnapshotPath(mediaId)
  if (cached) return cached
  const key = snapshotKey(mediaId)
  const pending = snapshotRequests.get(key)
  if (pending) return pending
  const request = resolveExportableSnapshotPath(mediaId, key)
  snapshotRequests.set(key, request)
  try {
    return await request
  } finally {
    if (snapshotRequests.get(key) === request) {
      snapshotRequests.delete(key)
    }
  }
}

async function resolveExportableSnapshotPath(mediaId: number, key: string): Promise<string | null> {
  if (!isDesktop.value) return null
  const generation = dragCacheGeneration
  const expires = Date.now() + SNAPSHOT_PATH_TTL_MS
  try {
    const dbGuid = getCurrentDbGuid()
    if (!dbGuid) return null
    if (isRemote.value) {
      const mainGeneration =
        typeof desktop.getDragCacheGeneration === 'function'
          ? await desktop.getDragCacheGeneration().catch(() => undefined)
          : undefined
      const response = await fetch(`${getApiBase()}/db/${dbGuid}/media/${mediaId}/file`, {
        cache: 'no-store',
      })
      if (!response.ok) return null
      const disposition = response.headers.get('content-disposition') || ''
      const encoded = disposition.match(/filename\*=UTF-8''([^;]+)/i)?.[1]
      const filename = encoded ? decodeURIComponent(encoded) : disposition.match(/filename="([^"]+)"/)?.[1] || `media-${mediaId}`
      const path = await desktop.cacheRemoteFile(
        filename,
        new Uint8Array(await response.arrayBuffer()),
        mainGeneration,
      )
      if (path) {
        if (generation !== dragCacheGeneration) {
          void desktop.evictDragCachePaths([path]).catch(() => {})
          return null
        }
        snapshotPathCache.set(key, { path, expires: Date.now() + SNAPSHOT_PATH_TTL_MS })
      }
      return path
    }
    const response = await fetch(
      `${getApiBase()}/db/${dbGuid}/media/${mediaId}/exportable-snapshot`,
      { method: 'POST' }
    )
    if (!response.ok) return null
    const payload = await response.json()
    if (!payload?.source_path) return null
    if (payload.format === 'passthrough') {
      // Nothing to embed — drag the original.
      if (generation === dragCacheGeneration) {
        snapshotPathCache.set(key, { path: payload.source_path, expires })
      }
      return payload.source_path
    }
    const path = await desktop.embedMetadata(payload)
    if (path) {
      if (generation !== dragCacheGeneration) return null
      snapshotPathCache.set(key, { path, expires })
      return path
    }
  } catch (e) {
    console.error('[useDesktopDrag] Failed to resolve exportable snapshot:', e)
  }
  return null
}

/**
 * A path on this computer for a media item. A remote server's file_path names
 * a file on that machine, so remote media goes through a local copy. Returns
 * null when the active server changed while the copy was being made.
 */
async function localMediaPath(mediaId: number, filePath: string): Promise<string | null> {
  if (!isRemote.value) return filePath
  const key = snapshotKey(mediaId)
  const path = await getExportableSnapshotPath(mediaId)
  if (key !== snapshotKey(mediaId)) return null
  if (!path) throw new Error('Could not prepare a local copy')
  return path
}

/**
 * Track whether the mouse button that began a gesture is still down. A
 * cancelled dragstart hands the pointer back to ordinary mouse events, so
 * mouseup (or a move with no buttons, or losing focus) marks the release.
 */
function watchButtonHeld(): { held: () => boolean; dispose: () => void; disposeAfterRelease: () => void } {
  if (typeof window === 'undefined') return { held: () => true, dispose: () => {}, disposeAfterRelease: () => {} }
  let held = true
  let disposeOnRelease = false
  // The gesture was a drag, not a click: swallow the click Chromium still
  // fires when a cancelled drag is released over the same control.
  const swallowClick = (e: Event) => { e.stopPropagation(); e.preventDefault() }
  const release = () => {
    if (!held) return
    held = false
    window.addEventListener('click', swallowClick, true)
    setTimeout(() => window.removeEventListener('click', swallowClick, true), 0)
    if (disposeOnRelease) dispose()
  }
  const move = (e: MouseEvent) => { if (e.buttons === 0) release() }
  function dispose() {
    window.removeEventListener('mouseup', release, true)
    window.removeEventListener('pointerup', release, true)
    window.removeEventListener('blur', release)
    window.removeEventListener('mousemove', move, true)
  }
  window.addEventListener('mouseup', release, true)
  window.addEventListener('pointerup', release, true)
  window.addEventListener('blur', release)
  window.addEventListener('mousemove', move, true)
  return {
    held: () => held,
    dispose,
    /** Keep guarding until the button comes up, so its click is swallowed. */
    disposeAfterRelease() {
      if (held) disposeOnRelease = true
      else dispose()
    },
  }
}

/**
 * Remote drag-out: make local copies, then start the native drag if the user
 * is still holding the button. Electron builds its own drag event from the
 * current pointer, so starting after the copy lands is safe; starting after
 * release would leave a stuck drag, so a release just keeps the copy cached
 * for the next drag. Copies come from the server we started with only.
 */
async function dragWhenReady(mediaIds: number[]): Promise<void> {
  const button = watchButtonHeld()
  const keys = mediaIds.map(snapshotKey)
  try {
    const paths = await Promise.all(mediaIds.map(getExportableSnapshotPath))
    if (mediaIds.some((id, i) => snapshotKey(id) !== keys[i])) return
    if (!paths.every(Boolean)) {
      addToast(mediaIds.length > 1 ? 'Could not copy these files from the server.' : 'Could not copy this file from the server.', 'error')
      return
    }
    if (!button.held()) return
    await startNativeDrag(paths as string[])
    // The OS drag now owns the pointer and its release.
    button.dispose()
  } catch (e) {
    console.error('[useDesktopDrag] Remote drag failed:', e)
    addToast('Could not start the drag.', 'error')
  } finally {
    button.disposeAfterRelease()
  }
}

export function useDesktopDrag() {
  const { getMediaItem } = useMediaApi()

  /**
   * Get the file path for a media item (with caching)
   */
  async function getFilePath(mediaId: number): Promise<string | null> {
    // Check cache first
    if (filePathCache.has(mediaId)) {
      return filePathCache.get(mediaId)!
    }

    try {
      const media = await getMediaItem(mediaId)
      if (media?.file_path) {
        filePathCache.set(mediaId, media.file_path)
        return media.file_path
      }
    } catch (e) {
      console.error('[useDesktopDrag] Failed to get media item:', e)
    }
    return null
  }

  /**
   * Handle drag start for a media item.
   * In the desktop shell, this will initiate a native file drag.
   * In browser, it falls back to setting data transfer.
   *
   * @param event - The drag event
   * @param mediaId - The media ID to drag
   * @param filePath - Optional pre-fetched file path (avoids async lookup)
   */
  async function handleDragStart(
    event: DragEvent,
    mediaId: number,
    filePath?: string
  ): Promise<void> {
    // Ensure Tauri is initialized before checking
    if (!initComplete) {
      event.preventDefault()
      void initDesktop()
      return
    }

    // If in the desktop shell with file path available, use native file drag exclusively
    // This must happen synchronously before any await to properly prevent browser drag
    console.log('[useDesktopDrag] handleDragStart called:', { isDesktop: isDesktop.value, filePath })
    if (isDesktop.value && filePath) {
      // Prevent browser drag immediately (must be sync)
      event.preventDefault()

      // A local drag starts at once with whatever path is ready: the
      // metadata-embedded snapshot (A1111 + Stimma chunks) when
      // prewarmDragSnapshot() has cached it, else the raw file, so a cold
      // miss never delays the drag. Remote media has no usable local path, so
      // it waits for its copy inside the gesture (see dragWhenReady).
      const cachedPreview = isRemote.value ? undefined : thumbnailPathCache.get(mediaId)
      const cachedSnapshot = cachedSnapshotPath(mediaId)
      if (isRemote.value && !cachedSnapshot) {
        // A remote file_path names a file on the server, so the drag needs a
        // local copy first. Fetch it inside the gesture and start the drag the
        // moment it lands, as long as the button is still down.
        await dragWhenReady([mediaId])
        return
      }
      const dragPath = cachedSnapshot || filePath

      startNativeDrag([dragPath], cachedPreview).catch((e) => {
        console.error('[useDesktopDrag] Native drag failed:', e)
      })

      // Warm the embedded snapshot + tidy small-thumbnail preview in the
      // background so the next drag of this item carries metadata and shows
      // the compact chip instead of the full file.
      if (!cachedSnapshot) {
        getExportableSnapshotPath(mediaId).catch(() => {})
      }
      if (!cachedPreview) {
        getThumbnailPath(mediaId)
          .then((p) => { if (p) thumbnailPathCache.set(mediaId, p) })
          .catch(() => {})
      }
      return
    }
    console.log('[useDesktopDrag] Falling back to browser drag')

    // If in the desktop shell but no file path, try to get it (async - browser drag may start)
    if (isDesktop.value && !filePath) {
      // Set internal data for in-app drag-drop as fallback
      event.dataTransfer?.setData('application/x-media-id', String(mediaId))
      if (event.dataTransfer) {
        event.dataTransfer.effectAllowed = 'copyMove'
      }

      try {
        const path = await getFilePath(mediaId)
        if (path) {
          // Can't preventDefault after async - native drag won't work perfectly
          // but at least in-app drag works via dataTransfer
          console.log('[useDesktopDrag] File path retrieved async, native drag may not work')
        }
      } catch (e) {
        console.error('[useDesktopDrag] Failed to get file path:', e)
      }
      return
    }

    // Browser mode - use dataTransfer for in-app drag-drop
    event.dataTransfer?.setData('application/x-media-id', String(mediaId))
    if (event.dataTransfer) {
      event.dataTransfer.effectAllowed = 'copyMove'
    }
  }

  /**
   * Handle drag start for multiple media items.
   */
  async function handleMultiDragStart(
    event: DragEvent,
    mediaIds: number[],
    filePaths?: string[]
  ): Promise<void> {
    // Ensure Tauri is initialized before checking
    if (!initComplete) {
      event.preventDefault()
      void initDesktop()
      return
    }

    // If in the desktop shell with file paths available, use native file drag exclusively
    if (isDesktop.value && filePaths && filePaths.length > 0) {
      // Prevent browser drag immediately (must be sync)
      event.preventDefault()

      // As in handleDragStart: local items drag at once from cached
      // snapshots or raw paths; remote items wait for their copies.
      if (isRemote.value && mediaIds.some((id) => !cachedSnapshotPath(id))) {
        await dragWhenReady(mediaIds)
        return
      }
      const resolvedPaths = mediaIds.map((id, i) => cachedSnapshotPath(id) || filePaths[i])
      const cachedPreview = isRemote.value ? undefined : thumbnailPathCache.get(mediaIds[0])

      startNativeDrag(resolvedPaths, cachedPreview).catch((e) => {
        console.error('[useDesktopDrag] Multi-file native drag failed:', e)
      })

      // Warm embedded snapshots + preview in the background for next time.
      mediaIds.forEach((id) => {
        if (!cachedSnapshotPath(id)) getExportableSnapshotPath(id).catch(() => {})
      })
      if (!cachedPreview) {
        getThumbnailPath(mediaIds[0])
          .then((p) => { if (p) thumbnailPathCache.set(mediaIds[0], p) })
          .catch(() => {})
      }
      return
    }

    // Browser mode or the desktop shell without pre-fetched paths - use dataTransfer
    event.dataTransfer?.setData('application/x-media-ids', JSON.stringify(mediaIds))
    if (event.dataTransfer) {
      event.dataTransfer.effectAllowed = 'copyMove'
    }

    // In the desktop shell without paths, try to get them async (browser drag already started)
    if (isDesktop.value && !filePaths) {
      try {
        const pathPromises = mediaIds.map(id => getFilePath(id))
        const results = await Promise.all(pathPromises)
        const paths = results.filter((p): p is string => p !== null)
        if (paths.length > 0) {
          console.log('[useDesktopDrag] Paths retrieved async, native drag may not work')
        }
      } catch (e) {
        console.error('[useDesktopDrag] Failed to get file paths:', e)
      }
    }
  }

  /**
   * Pre-cache a file path for faster drag initiation
   */
  function cacheFilePath(mediaId: number, filePath: string) {
    filePathCache.set(mediaId, filePath)
  }

  /**
   * Resolve the metadata-embedded snapshot (and compact drag preview) for an
   * item ahead of any drag, so a local drag carries embedded metadata from
   * the start (see handleDragStart). Call this when an item becomes
   * the likely drag target, e.g. when shown in the slideshow. No-op outside
   * the desktop shell, and skipped in remote desktop mode so merely viewing a
   * slide never downloads full-size media into `<temp>/stimma-drag/`.
   */
  async function prewarmDragSnapshot(mediaId: number): Promise<void> {
    await initDesktop()
    if (!shouldPrewarmDragSnapshot(isDesktop.value, isRemote.value)) return
    if (!cachedSnapshotPath(mediaId)) {
      getExportableSnapshotPath(mediaId).catch(() => {})
    }
    if (!thumbnailPathCache.has(mediaId)) {
      getThumbnailPath(mediaId)
        .then((p) => { if (p) thumbnailPathCache.set(mediaId, p) })
        .catch(() => {})
    }
  }

  return {
    isDesktop,
    handleDragStart,
    handleMultiDragStart,
    cacheFilePath,
    getFilePath,
    prewarmDragSnapshot,
    clearRemoteDragCache,
    async revealMediaFile(mediaId: number, filePath: string) {
      const path = await localMediaPath(mediaId, filePath)
      if (path) await desktop.revealItemInDir(path)
    },
    /** Open with this computer's default app; remote media opens a local copy. */
    async openMediaFile(mediaId: number, filePath: string) {
      const path = await localMediaPath(mediaId, filePath)
      if (path) await desktop.openPath(path)
    },
  }
}

export { shouldPrewarmDragSnapshot }

/**
 * Evict cached drag-out paths in memory and wipe `<temp>/stimma-drag/` on
 * disk so permanently deleted media never lingers in OS temp storage.
 */
export async function clearRemoteDragCache(mediaIds?: Iterable<number>): Promise<void> {
  if (mediaIds) {
    const idSet = new Set<number>()
    for (const id of mediaIds) {
      if (typeof id === 'number' && Number.isFinite(id)) idSet.add(id)
    }
    if (idSet.size > 0) {
      dragCacheGeneration += 1
      for (const id of idSet) {
        filePathCache.delete(id)
        thumbnailPathCache.delete(id)
      }
      for (const key of [...snapshotPathCache.keys()]) {
        const lastColon = key.lastIndexOf(':')
        const parsedId = lastColon >= 0 ? Number(key.slice(lastColon + 1)) : NaN
        if (idSet.has(parsedId)) {
          snapshotPathCache.delete(key)
        }
      }
      for (const key of [...snapshotRequests.keys()]) {
        const lastColon = key.lastIndexOf(':')
        const parsedId = lastColon >= 0 ? Number(key.slice(lastColon + 1)) : NaN
        if (idSet.has(parsedId)) {
          snapshotRequests.delete(key)
        }
      }
    } else {
      clearLocalDragCaches()
    }
  } else {
    clearLocalDragCaches()
  }

  if (checkIsDesktop()) {
    await desktop.clearDragCache().catch(() => {})
  }
}

